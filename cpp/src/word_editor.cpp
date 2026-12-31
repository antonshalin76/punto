#include "punto/word_editor.hpp"

#include "punto/clipboard_manager.hpp"
#include "punto/desktop_layout_client.hpp"
#include "punto/key_entry_text.hpp"
#include "punto/macro_lock.hpp"
#include "punto/text_processor.hpp"
#include "punto/x11_session.hpp"

#include <glib.h>
#include <xcb/res.h>
#include <xcb/xinput.h>
#include <xcb/xtest.h>
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wkeyword-macro"
#endif
#define explicit explicit_value
#include <xcb/xkb.h>
#undef explicit
#if defined(__clang__)
#pragma clang diagnostic pop
#endif
#include <xkbcommon/xkbcommon.h>

#include <algorithm>
#include <array>
#include <bitset>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <limits>
#include <memory>
#include <optional>
#include <span>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>
#include <vector>

namespace punto {
namespace {

#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
extern "C" void punto_e2e_before_paste_receipt_arm();
extern "C" void punto_e2e_before_paste_publication();
extern "C" void punto_e2e_before_paste_retry();
extern "C" void punto_e2e_after_replay_layout(std::int64_t deadline_ns);
extern "C" void punto_e2e_after_paste_receipt_arm();
extern "C" void punto_e2e_before_paste_chord();
extern "C" void punto_e2e_terminal_proof(std::size_t erased, bool paste);
extern "C" void punto_e2e_before_terminal_erase_proof(std::size_t erased);
extern "C" void punto_e2e_before_terminal_activation();
extern "C" void punto_e2e_before_repair_tap();
extern "C" std::int64_t punto_e2e_after_paste_delivered(void (*pump)(void *),
                                                        void *owner);
extern "C" void punto_e2e_after_word_dispatch(bool before_state);
extern "C" bool punto_e2e_expire_post_dispatch_poll();
extern "C" bool punto_e2e_expire_layout_poll();
extern "C" void punto_e2e_before_clipboard_open();
extern "C" void punto_e2e_before_post_dispatch_wait();
extern "C" void punto_e2e_before_raw_key_observation();
extern "C" void punto_e2e_after_raw_key_observation();
extern "C" void punto_e2e_set_layout_connection(xcb_connection_t *connection);
extern "C" void punto_e2e_before_word_replay();
extern "C" std::int64_t punto_e2e_layout_cleanup_phase(int phase);
extern "C" void punto_e2e_delay_layout_cleanup();
extern "C" xcb_window_t punto_e2e_observed_cleanup_focus(xcb_window_t focus);
extern "C" void punto_e2e_before_selection_revalidation();
extern "C" void punto_e2e_before_completed_selection_read();
extern "C" std::int64_t
punto_e2e_prepared_cleanup_hard_deadline(std::int64_t deadline_ns);
extern "C" std::int64_t
punto_e2e_selection_confirmation_deadline(std::int64_t deadline_ns);
extern "C" std::int64_t
punto_e2e_selection_observed_deadline(std::int64_t deadline_ns);
extern "C" void punto_e2e_cleanup_receipt_retained();
extern "C" bool punto_e2e_revoke_cleanup_lease();
extern "C" bool punto_e2e_bypass_cleanup_selection_identity();
extern "C" void punto_e2e_cleanup_authority_rejected(const char *reason);
extern "C" void punto_e2e_replay_boundary(bool submitted);
#endif

using Clock = std::chrono::steady_clock;
using Deadline = Clock::time_point;
constexpr auto kClipboardBudget = std::chrono::milliseconds{10};
constexpr auto kMacroBudget = std::chrono::milliseconds{300};
constexpr auto kLayoutTransitionBudget = std::chrono::milliseconds{1000};
constexpr auto kTotalMacroBudget = std::chrono::milliseconds{3500};
constexpr auto kExtendedLayoutClientSettle = std::chrono::milliseconds{250};
constexpr auto kFastLayoutClientSettle = std::chrono::milliseconds{5};
constexpr auto kSelectionClientSettle = std::chrono::milliseconds{30};
constexpr auto kDesktopLayoutCleanupBudget = std::chrono::milliseconds{300};
constexpr auto kSelectionCleanupBudget = std::chrono::milliseconds{300};
constexpr auto kPendingPasteEditBlockBudget = std::chrono::milliseconds{500};
constexpr auto kPendingPasteNoReceiptBudget = std::chrono::seconds{2};
constexpr auto kPendingPasteReceiptQuietBudget = std::chrono::milliseconds{250};
constexpr auto kPendingPasteReceiptMaxBudget = std::chrono::milliseconds{1000};
constexpr auto kPendingPasteRestoreReserve = std::chrono::milliseconds{200};
constexpr auto kRawKeyObservationBudget = std::chrono::milliseconds{5};
constexpr auto kBrowserReplayStrokeLimit =
    kMacroBudget / kRawKeyObservationBudget;
constexpr std::size_t kMaxRawKeyEvents = 256;
constexpr std::size_t kMaxCharacters = 128;
constexpr xcb_keycode_t kShift = KEY_LEFTSHIFT + 8;
constexpr xcb_keycode_t kLeft = KEY_LEFT + 8;
constexpr xcb_keycode_t kRight = KEY_RIGHT + 8;
constexpr xcb_keycode_t kBackspace = KEY_BACKSPACE + 8;
constexpr xcb_keycode_t kTab = KEY_TAB + 8;
constexpr xcb_keycode_t kSpace = KEY_SPACE + 8;
constexpr xcb_keycode_t kControl = KEY_LEFTCTRL + 8;
constexpr xcb_keycode_t kPaste = KEY_V + 8;
constexpr xcb_keycode_t kTerminalPaste = KEY_INSERT + 8;
constexpr xcb_keycode_t kUndo = KEY_Z + 8;

template <typename T> using Reply = std::unique_ptr<T, decltype(&std::free)>;

template <typename Function> class ScopeExit {
public:
  explicit ScopeExit(Function function) : function_(std::move(function)) {}
  ScopeExit(const ScopeExit &) = delete;
  ScopeExit &operator=(const ScopeExit &) = delete;
  ~ScopeExit() { function_(); }

private:
  Function function_;
};

template <typename T>
Reply<T> reply(BoundedXcbConnection &connection, unsigned int sequence,
               Deadline deadline,
               x11_detail::XcbOperationResult *operation_result = nullptr) {
  x11_detail::XcbOperationResult local_result{};
  auto &result = operation_result == nullptr ? local_result : *operation_result;
  return Reply<T>{
      static_cast<T *>(connection.wait_for_reply(sequence, deadline, result)),
      &std::free};
}

template <typename T>
Reply<T>
read_reply(BoundedXcbConnection &connection, unsigned int sequence,
           Deadline deadline,
           x11_detail::XcbOperationResult *operation_result = nullptr) {
  x11_detail::XcbOperationResult local_result{};
  auto &result = operation_result == nullptr ? local_result : *operation_result;
  return Reply<T>{static_cast<T *>(connection.wait_for_read_reply(
                      sequence, deadline, result)),
                  &std::free};
}

bool checked(BoundedXcbConnection &connection, xcb_void_cookie_t cookie,
             Deadline deadline,
             x11_detail::XcbOperationResult *operation_result = nullptr) {
  x11_detail::XcbOperationResult local_result{};
  auto &result = operation_result == nullptr ? local_result : *operation_result;
  return connection.check_request(cookie, deadline, result);
}

struct Stroke {
  std::string text;
  xcb_keycode_t key;
  std::uint8_t group;
  bool shifted;
  bool operator==(const Stroke &) const = default;
};

struct KeyboardPlan {
  std::vector<Stroke> alphabet;
  std::array<std::uint8_t, 256> modifier_masks{};
  std::vector<std::uint64_t> xkb_identity;
  std::vector<std::uint64_t> xkb_map_identity;
  std::uint8_t num_lock_mask = 0;
  std::uint8_t caps_lock_mask = 0;
  bool operator==(const KeyboardPlan &) const = default;
};

constexpr std::uint16_t kXkbMapIdentityParts =
    XCB_XKB_MAP_PART_KEY_TYPES | XCB_XKB_MAP_PART_KEY_SYMS |
    XCB_XKB_MAP_PART_MODIFIER_MAP | XCB_XKB_MAP_PART_VIRTUAL_MODS;

std::optional<std::vector<std::uint64_t>>
xkb_map_identity(xcb_xkb_get_map_reply_t *map) {
  if (map == nullptr ||
      (map->present & kXkbMapIdentityParts) != kXkbMapIdentityParts)
    return std::nullopt;
  std::vector<std::uint64_t> identity;
  const auto append = [&](const auto value) {
    identity.push_back(static_cast<std::uint64_t>(value));
  };
  append(map->deviceID);
  append(map->minKeyCode);
  append(map->maxKeyCode);
  append(map->present);
  append(map->firstType);
  append(map->nTypes);
  append(map->totalTypes);
  append(map->firstKeySym);
  append(map->totalSyms);
  append(map->nKeySyms);
  append(map->firstModMapKey);
  append(map->nModMapKeys);
  append(map->totalModMapKeys);
  append(map->virtualMods);
  xcb_xkb_get_map_map_t contents{};
  xcb_xkb_get_map_map_unpack(xcb_xkb_get_map_map(map), map->nTypes,
                             map->nKeySyms, map->nKeyActions, map->totalActions,
                             map->totalKeyBehaviors, map->virtualMods,
                             map->totalKeyExplicit, map->totalModMapKeys,
                             map->totalVModMapKeys, map->present, &contents);
  auto types = xcb_xkb_get_map_map_types_rtrn_iterator(map, &contents);
  for (; types.rem > 0; xcb_xkb_key_type_next(&types)) {
    const auto *type = types.data;
    append(type->mods_mask);
    append(type->mods_mods);
    append(type->mods_vmods);
    append(type->numLevels);
    append(type->nMapEntries);
    append(type->hasPreserve);
    auto entries = xcb_xkb_key_type_map_iterator(type);
    for (; entries.rem > 0; xcb_xkb_kt_map_entry_next(&entries)) {
      append(entries.data->active);
      append(entries.data->mods_mask);
      append(entries.data->level);
      append(entries.data->mods_mods);
      append(entries.data->mods_vmods);
    }
    auto preserves = xcb_xkb_key_type_preserve_iterator(type);
    for (; preserves.rem > 0; xcb_xkb_mod_def_next(&preserves)) {
      append(preserves.data->mask);
      append(preserves.data->realMods);
      append(preserves.data->vmods);
    }
  }
  auto syms = xcb_xkb_get_map_map_syms_rtrn_iterator(map, &contents);
  for (; syms.rem > 0; xcb_xkb_key_sym_map_next(&syms)) {
    for (const auto type_index : syms.data->kt_index)
      append(type_index);
    append(syms.data->groupInfo);
    append(syms.data->width);
    append(syms.data->nSyms);
    const auto *keysyms = xcb_xkb_key_sym_map_syms(syms.data);
    for (int index = 0; index < xcb_xkb_key_sym_map_syms_length(syms.data);
         ++index)
      append(keysyms[index]);
  }
  const auto *virtual_mods = xcb_xkb_get_map_map_vmods_rtrn(&contents);
  for (unsigned int bit = 0; bit < 16; ++bit) {
    if ((map->virtualMods & (1U << bit)) != 0)
      append(*virtual_mods++);
  }
  const auto *modmap = xcb_xkb_get_map_map_modmap_rtrn(&contents);
  const int modmap_length =
      xcb_xkb_get_map_map_modmap_rtrn_length(map, &contents);
  if (modmap_length != static_cast<int>(map->totalModMapKeys) ||
      (modmap_length > 0 && modmap == nullptr)) {
    return std::nullopt;
  }
  for (unsigned int index = 0; index < map->totalModMapKeys; ++index) {
    append(modmap[index].keycode);
    append(modmap[index].mods);
  }
  return identity;
}

Reply<xcb_xkb_get_map_reply_t>
fetch_xkb_map(BoundedXcbConnection &connection, Deadline deadline,
              bool retain_on_timeout = false) {
  if (!connection.is_open()) {
    return Reply<xcb_xkb_get_map_reply_t>{nullptr, &std::free};
  }
  const auto sequence =
      xcb_xkb_get_map(connection.get(), XCB_XKB_ID_USE_CORE_KBD,
                      kXkbMapIdentityParts, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                      0, 0, 0, 0)
          .sequence;
  auto map = retain_on_timeout
                 ? read_reply<xcb_xkb_get_map_reply_t>(connection, sequence,
                                                       deadline)
                 : reply<xcb_xkb_get_map_reply_t>(connection, sequence,
                                                  deadline);
  if (!map || (map->present & kXkbMapIdentityParts) != kXkbMapIdentityParts) {
    return Reply<xcb_xkb_get_map_reply_t>{nullptr, &std::free};
  }
  return map;
}

Reply<xcb_xkb_get_map_reply_t>
xkb_map_matching_identity(BoundedXcbConnection &connection,
                          std::span<const std::uint64_t> expected_identity,
                          Deadline deadline, bool retain_on_timeout = false) {
  auto map = fetch_xkb_map(connection, deadline, retain_on_timeout);
  if (!map || map->firstType != 0 || map->nTypes == 0) {
    return Reply<xcb_xkb_get_map_reply_t>{nullptr, &std::free};
  }
  const auto identity = xkb_map_identity(map.get());
  if (!identity || !std::ranges::equal(*identity, expected_identity)) {
    return Reply<xcb_xkb_get_map_reply_t>{nullptr, &std::free};
  }
  return map;
}

std::optional<KeyboardPlan> make_keyboard_plan(BoundedXcbConnection &connection,
                                               Deadline deadline) {
  if (!connection.is_open()) {
    return std::nullopt;
  }
  const auto *setup = xcb_get_setup(connection.get());
  const auto count =
      static_cast<std::uint8_t>(setup->max_keycode - setup->min_keycode + 1);
  auto map = reply<xcb_get_keyboard_mapping_reply_t>(
      connection,
      xcb_get_keyboard_mapping(connection.get(), setup->min_keycode, count)
          .sequence,
      deadline);
  if (!map || map->keysyms_per_keycode < 4) {
    return std::nullopt;
  }
  const auto *symbols = xcb_get_keyboard_mapping_keysyms(map.get());
  const auto symbol_at = [&](xcb_keycode_t key, unsigned int column) {
    const auto row = static_cast<std::size_t>(key - setup->min_keycode);
    return symbols[row * map->keysyms_per_keycode + column];
  };
  if (kBackspace < setup->min_keycode || kRight > setup->max_keycode ||
      symbol_at(kShift, 0) != XKB_KEY_Shift_L ||
      symbol_at(kControl, 0) != XKB_KEY_Control_L ||
      symbol_at(kLeft, 0) != XKB_KEY_Left ||
      symbol_at(kRight, 0) != XKB_KEY_Right ||
      symbol_at(kBackspace, 0) != XKB_KEY_BackSpace) {
    return std::nullopt;
  }

  auto modifiers = reply<xcb_get_modifier_mapping_reply_t>(
      connection, xcb_get_modifier_mapping(connection.get()).sequence,
      deadline);
  if (!modifiers) {
    return std::nullopt;
  }
  KeyboardPlan plan;
  plan.xkb_identity.reserve(
      16U + static_cast<std::size_t>(
                xcb_get_keyboard_mapping_keysyms_length(map.get())));
  const auto append_identity = [&](const auto value) {
    plan.xkb_identity.push_back(static_cast<std::uint64_t>(value));
  };
  append_identity(setup->min_keycode);
  append_identity(setup->max_keycode);
  append_identity(map->keysyms_per_keycode);
  append_identity(xcb_get_keyboard_mapping_keysyms_length(map.get()));
  for (int index = 0;
       index < xcb_get_keyboard_mapping_keysyms_length(map.get()); ++index)
    append_identity(symbols[index]);
  const auto *modifier_keys =
      xcb_get_modifier_mapping_keycodes(modifiers.get());
  append_identity(modifiers->keycodes_per_modifier);
  append_identity(xcb_get_modifier_mapping_keycodes_length(modifiers.get()));
  for (int index = 0;
       index < xcb_get_modifier_mapping_keycodes_length(modifiers.get());
       ++index)
    append_identity(modifier_keys[index]);
  for (unsigned int slot = 0; slot < 8; ++slot) {
    for (unsigned int i = 0; i < modifiers->keycodes_per_modifier; ++i) {
      const auto key =
          modifier_keys[slot * modifiers->keycodes_per_modifier + i];
      plan.modifier_masks[key] |= static_cast<std::uint8_t>(1U << slot);
    }
  }
  bool caps_found = false;
  bool only_caps = true;
  bool shift_found = false;
  bool control_found = false;
  for (unsigned int i = 0; i < modifiers->keycodes_per_modifier; ++i) {
    shift_found |= modifier_keys[i] == kShift;
    control_found |=
        modifier_keys[2U * modifiers->keycodes_per_modifier + i] == kControl;
    const auto key = modifier_keys[modifiers->keycodes_per_modifier + i];
    if (key == 0) {
      continue;
    }
    if (key < setup->min_keycode || key > setup->max_keycode) {
      only_caps = false;
      continue;
    }
    caps_found = true;
    only_caps &= symbol_at(key, 0) == XKB_KEY_Caps_Lock;
    for (unsigned int column = 0; column < map->keysyms_per_keycode; ++column) {
      const auto symbol = symbol_at(key, column);
      only_caps &= symbol == XKB_KEY_NoSymbol || symbol == XKB_KEY_Caps_Lock;
    }
  }
  if (!shift_found || !control_found) {
    return std::nullopt;
  }
  if (caps_found && only_caps) {
    plan.caps_lock_mask = XCB_MOD_MASK_LOCK;
  }
  for (unsigned int slot = 3; slot < 8; ++slot) {
    bool found = false;
    bool only_num_lock = true;
    for (unsigned int i = 0; i < modifiers->keycodes_per_modifier; ++i) {
      const auto key =
          modifier_keys[slot * modifiers->keycodes_per_modifier + i];
      if (key == 0) {
        continue;
      }
      if (key < setup->min_keycode || key > setup->max_keycode) {
        only_num_lock = false;
        break;
      }
      bool num_lock_key = false;
      for (unsigned int column = 0; column < map->keysyms_per_keycode;
           ++column) {
        const auto symbol = symbol_at(key, column);
        num_lock_key |= symbol == XKB_KEY_Num_Lock;
        only_num_lock &=
            symbol == XKB_KEY_NoSymbol || symbol == XKB_KEY_Num_Lock;
      }
      only_num_lock &= num_lock_key;
      found = true;
    }
    if (found && only_num_lock) {
      plan.num_lock_mask |= static_cast<std::uint8_t>(1U << slot);
    }
  }

  for (std::size_t code = KEY_1; code < kScancodeToChar.size(); ++code) {
    if (code != KEY_SPACE &&
        ((code > KEY_SLASH &&
          !is_keypad_text_key(static_cast<std::uint16_t>(code))) ||
         kScancodeToChar[code] == '\0')) {
      continue;
    }
    const auto key = static_cast<xcb_keycode_t>(code + 8);
    if (key < setup->min_keycode || key > setup->max_keycode) {
      return std::nullopt;
    }
    for (std::uint8_t group = 0; group < 2; ++group) {
      for (unsigned int shift = 0; shift < 2; ++shift) {
        const KeyEntry entry{static_cast<std::uint16_t>(code), shift != 0};
        std::array<char, 8> bytes{};
        const int length = xkb_keysym_to_utf8(
            symbol_at(key, group * 2U + shift), bytes.data(), bytes.size());
        if (length <= 1)
          continue;
        const std::string actual{bytes.data(),
                                 static_cast<std::size_t>(length - 1)};
        if (utf8_codepoint_count(actual) != 1 ||
            g_unichar_iscntrl(g_utf8_get_char(actual.data())))
          continue;
        const auto expected = key_entries_to_visible_text_checked(
            std::span<const KeyEntry>{&entry, 1}, group);
        const bool matches = expected && *expected == actual;
        // Reject swapped or non-QWERTY language groups before any action.
        const char qwerty = kScancodeToChar[code];
        if (!matches && qwerty >= 'a' && qwerty <= 'z') {
          return std::nullopt;
        }
        plan.alphabet.push_back(Stroke{actual, key, group, shift != 0});
      }
    }
  }
  if (kTab >= setup->min_keycode && kTab <= setup->max_keycode &&
      symbol_at(kTab, 0) == XKB_KEY_Tab) {
    plan.alphabet.push_back(Stroke{"\t", kTab, 0, false});
    if (symbol_at(kTab, 2) == XKB_KEY_Tab ||
        symbol_at(kTab, 2) == XKB_KEY_NoSymbol)
      plan.alphabet.push_back(Stroke{"\t", kTab, 1, false});
  }

  auto xkb_map = fetch_xkb_map(connection, deadline);
  if (!xkb_map)
    return std::nullopt;
  auto map_identity = xkb_map_identity(xkb_map.get());
  if (!map_identity)
    return std::nullopt;
  plan.xkb_map_identity = std::move(*map_identity);
  plan.xkb_identity.insert(plan.xkb_identity.end(),
                           plan.xkb_map_identity.begin(),
                           plan.xkb_map_identity.end());
  return plan;
}

enum class Translation { None, Exact, Editor };

bool resolve_locked_levels(
    BoundedXcbConnection &connection, std::uint8_t locks,
    std::uint8_t num_lock_mask, std::span<const std::uint64_t> expected_identity,
    std::span<Stroke> expected, std::span<Stroke> replacement, Deadline deadline,
    bool terminal_paste = false, Translation translation = Translation::None,
    std::span<const KeyEntry> physical_keys = {},
    bool match_replacement_text = false,
    std::array<PrintableKeys, 2> *printable_by_group = nullptr,
    const std::array<std::uint8_t, 256> *modifier_masks = nullptr) {
  if (printable_by_group != nullptr) {
    *printable_by_group = {};
  }
  if (!physical_keys.empty() && physical_keys.size() != expected.size())
    return false;
  auto map = xkb_map_matching_identity(connection, expected_identity, deadline);
  if (!map) {
    return false;
  }
  xcb_xkb_get_map_map_t contents{};
  xcb_xkb_get_map_map_unpack(xcb_xkb_get_map_map(map.get()), map->nTypes,
                             map->nKeySyms, map->nKeyActions, map->totalActions,
                             map->totalKeyBehaviors, map->virtualMods,
                             map->totalKeyExplicit, map->totalModMapKeys,
                             map->totalVModMapKeys, map->present, &contents);
  std::array<std::uint8_t, 16> virtual_masks{};
  const auto *virtual_values = xcb_xkb_get_map_map_vmods_rtrn(&contents);
  for (unsigned int i = 0; i < virtual_masks.size(); ++i) {
    if ((map->virtualMods & (1U << i)) != 0) {
      virtual_masks[i] = *virtual_values++;
    }
  }
  struct Type {
    const xcb_xkb_key_type_t *value = nullptr;
    std::uint8_t mask = 0;
    bool valid = false;
  };
  std::array<Type, 256> key_types{};
  auto types = xcb_xkb_get_map_map_types_rtrn_iterator(map.get(), &contents);
  for (unsigned int i = 0; types.rem > 0; ++i, xcb_xkb_key_type_next(&types)) {
    if (i >= map->nTypes || types.data->numLevels == 0 ||
        (types.data->mods_vmods & ~map->virtualMods) != 0) {
      return false;
    }
    std::uint8_t mask = types.data->mods_mask | types.data->mods_mods;
    bool resolved = true;
    for (unsigned int bit = 0; bit < virtual_masks.size(); ++bit) {
      if ((types.data->mods_vmods & (1U << bit)) != 0) {
        resolved &= virtual_masks[bit] != 0;
        mask |= virtual_masks[bit];
      }
    }
    key_types[i] = Type{types.data, mask, resolved};
  }
  std::bitset<256> needed;
  needed.set(kShift);
  needed.set(kLeft);
  needed.set(kRight);
  needed.set(kBackspace);
  needed.set(kControl);
  needed.set(kPaste);
  if (terminal_paste)
    needed.set(kTerminalPaste);
  needed.set(kUndo);
  const auto controls = needed;
  for (const auto &stroke : expected) {
    needed.set(stroke.key);
  }
  for (const auto &stroke : replacement) {
    needed.set(stroke.key);
  }
  const auto level_for = [&](const Type &type, unsigned int shift) {
    const auto mask = (locks | (shift ? XCB_MOD_MASK_SHIFT : 0)) & type.mask;
    unsigned int level = 0;
    auto entries = xcb_xkb_key_type_map_iterator(type.value);
    for (; entries.rem > 0; xcb_xkb_kt_map_entry_next(&entries)) {
      if (entries.data->active && entries.data->mods_mask == mask)
        level = entries.data->level;
    }
    return level;
  };
  auto keys = xcb_xkb_get_map_map_syms_rtrn_iterator(map.get(), &contents);
  unsigned int key = map->firstKeySym;
  for (; keys.rem > 0; ++key, xcb_xkb_key_sym_map_next(&keys)) {
    if (key >= needed.size()) {
      return false;
    }
    const unsigned int groups = keys.data->groupInfo & 0x0fU;
    if (printable_by_group != nullptr && key >= 8 && key != kTab) {
      const auto code = static_cast<std::size_t>(key - 8);
      const int sym_length = xcb_xkb_key_sym_map_syms_length(keys.data);
      if ((code == KEY_LEFTSHIFT || code == KEY_RIGHTSHIFT) &&
          modifier_masks && (*modifier_masks)[key] == XCB_MOD_MASK_SHIFT) {
        for (auto &printable : *printable_by_group)
          printable.shifts.set(code);
      }
      if (code < KEY_CNT && sym_length > 0 &&
          (modifier_masks == nullptr || (*modifier_masks)[key] == 0) &&
          !is_modifier(static_cast<ScanCode>(code)) && groups > 0 &&
          groups <= std::size(keys.data->kt_index)) {
        const auto *symbols = xcb_xkb_key_sym_map_syms(keys.data);
        const auto sym_count = static_cast<unsigned int>(sym_length);
        for (unsigned int group = 0; group < 2; ++group) {
          const unsigned int effective = group % groups;
          const auto type_index = keys.data->kt_index[effective];
          if (type_index >= map->nTypes || !key_types[type_index].valid) {
            continue;
          }
          const auto &type = key_types[type_index];
          for (unsigned int shift = 0; shift < 2; ++shift) {
            const auto level = level_for(type, shift);
            const auto offset = effective * keys.data->width + level;
            if (level >= type.value->numLevels || level >= keys.data->width ||
                offset >= sym_count) {
              continue;
            }
            std::array<char, 8> text{};
            const int length =
                xkb_keysym_to_utf8(symbols[offset], text.data(), text.size());
            if (length <= 1) {
              continue;
            }
            const std::string_view utf8{text.data(),
                                        static_cast<std::size_t>(length - 1)};
            if (!g_utf8_validate(utf8.data(), static_cast<gssize>(utf8.size()),
                                 nullptr) ||
                utf8_codepoint_count(utf8) != 1) {
              continue;
            }
            const gunichar ch = g_utf8_get_char(utf8.data());
            if (!g_unichar_isprint(ch) || g_unichar_iscntrl(ch) || ch == '\t') {
              continue;
            }
            (*printable_by_group)[group].levels[shift].set(code);
          }
        }
      }
    }
    if (!needed.test(key)) {
      continue;
    }
    if (groups == 0 || groups > std::size(keys.data->kt_index)) {
      return false;
    }
    if (terminal_paste && key == kTerminalPaste) {
      const auto *symbols = xcb_xkb_key_sym_map_syms(keys.data);
      const int count = xcb_xkb_key_sym_map_syms_length(keys.data);
      if (count <= 0 || symbols[0] != XKB_KEY_Insert ||
          !std::all_of(symbols, symbols + count, [](auto symbol) {
            return symbol == XKB_KEY_NoSymbol || symbol == XKB_KEY_Insert;
          })) {
        return false;
      }
    }
    // Prove all declared groups, including those reached by group redirects.
    // A non-neutral unused group is conservatively unsupported as well.
    for (unsigned int group = 0; group < groups; ++group) {
      const auto type = keys.data->kt_index[group];
      if (type >= map->nTypes || !key_types[type].valid ||
          (controls.test(key) &&
           (key_types[type].mask &
            ~(XCB_MOD_MASK_SHIFT | XCB_MOD_MASK_LOCK | num_lock_mask)) != 0) ||
          ((key_types[type].mask & num_lock_mask) != 0 &&
           (key < 8 ||
            !is_keypad_text_key(static_cast<std::uint16_t>(key - 8))))) {
        return false;
      }
    }
    const auto text_at = [&](unsigned int group,
                             unsigned int level) -> std::optional<std::string> {
      group %= groups;
      const auto &type = key_types[keys.data->kt_index[group]];
      const auto offset = group * keys.data->width + level;
      if (level >= type.value->numLevels || level >= keys.data->width ||
          offset >= static_cast<unsigned int>(
                        xcb_xkb_key_sym_map_syms_length(keys.data)))
        return std::nullopt;
      std::array<char, 8> text{};
      const auto symbol = xcb_xkb_key_sym_map_syms(keys.data)[offset];
      // A literal Tab in a native word is preserved by clipboard transfer.
      // Never synthesize a Tab keystroke to reinsert that separator.
      if (key == kTab && symbol == XKB_KEY_Tab)
        return "\t";
      const int size = xkb_keysym_to_utf8(symbol, text.data(), text.size());
      if (size <= 1 || g_unichar_iscntrl(g_utf8_get_char(text.data())))
        return std::nullopt;
      return std::string{text.data(), static_cast<std::size_t>(size - 1)};
    };
    const auto solve = [&](Stroke &stroke, const KeyEntry *physical = nullptr,
                           bool match_text = false) {
      if (stroke.key != key) {
        return true;
      }
      const auto &type = key_types[keys.data->kt_index[stroke.group % groups]];
      if (physical && stroke.key != physical->code + 8)
        return false;
      // Editors can change letter case. Prefer the recorded Shift, then ask
      // this key's actual XKB type whether the opposite level matches.
      if (physical && translation == Translation::Editor &&
          g_unichar_isalpha(g_utf8_get_char(stroke.text.c_str()))) {
        stroke.shifted = physical->shifted;
        match_text = true;
      }
      const unsigned int desired = stroke.shifted ? 1U : 0U;
      for (unsigned int attempt = 0; attempt < 2; ++attempt) {
        const unsigned int shift =
            match_text
                ? (static_cast<unsigned int>(stroke.shifted) + attempt) % 2
                : attempt;
        if (physical && !match_text && (shift != 0) != physical->shifted)
          continue;
        const auto level = level_for(type, shift);
        const bool matches = physical || match_text
                                 ? text_at(stroke.group, level) == stroke.text
                                 : level == desired;
        if (matches && level < type.value->numLevels) {
          stroke.shifted = shift != 0;
          if (translation != Translation::None) {
            const auto target_group =
                static_cast<std::uint8_t>(1 - stroke.group);
            const auto target =
                static_cast<unsigned int>(target_group) % groups;
            const auto &target_type = key_types[keys.data->kt_index[target]];
            const auto target_level = level_for(target_type, shift);
            const auto text = text_at(target, target_level);
            if (!text)
              return false;
            stroke.text = *text;
            stroke.group = target_group;
          }
          return true;
        }
      }
      return false;
    };
    for (std::size_t i = 0; i < expected.size(); ++i) {
      if (!solve(expected[i],
                 physical_keys.empty() ? nullptr : &physical_keys[i])) {
        return false;
      }
    }
    for (auto &stroke : replacement) {
      if (!solve(stroke, nullptr, match_replacement_text)) {
        return false;
      }
    }
    needed.reset(key);
  }
  return needed.none();
}

std::optional<std::vector<Stroke>>
plan_text(std::string_view text, const std::vector<Stroke> &alphabet,
          std::uint8_t preferred_group) {
  if (text.empty() || text.size() > kMaxCharacters * 2) {
    return std::nullopt;
  }
  std::vector<Stroke> plan;
  const auto target_group = preferred_group;
  while (!text.empty() && plan.size() < kMaxCharacters) {
    // The final separator belongs to the destination layout, even when
    // the preceding letter needs the other group (e.g. a same-layout undo).
    if (text == " ")
      preferred_group = target_group;
    const Stroke *found = nullptr;
    for (const auto &stroke : alphabet) {
      if (stroke.group == preferred_group && text.starts_with(stroke.text)) {
        found = &stroke;
        break;
      }
    }
    for (const auto &stroke : alphabet) {
      if (found != nullptr) {
        break;
      }
      if (text.starts_with(stroke.text)) {
        found = &stroke;
        break;
      }
    }
    if (found == nullptr) {
      return std::nullopt;
    }
    plan.push_back(*found);
    preferred_group = found->group;
    text.remove_prefix(found->text.size());
  }
  return text.empty() ? std::optional{std::move(plan)} : std::nullopt;
}

std::vector<KeyEntry> replacement_physical_keys(
    BoundedXcbConnection &connection, const KeyboardPlan &keyboard,
    std::string_view source, std::string_view replacement, int source_group,
    int target_group, std::uint8_t locks, Deadline deadline,
    std::span<const KeyEntry> physical_keys) {
  if (physical_keys.empty())
    return {};
  auto expected = plan_text(source, keyboard.alphabet,
                            static_cast<std::uint8_t>(source_group));
  auto result = plan_text(replacement, keyboard.alphabet,
                          static_cast<std::uint8_t>(target_group));
  if (!expected || !result || expected->size() != physical_keys.size() ||
      result->size() != physical_keys.size())
    return {};
  for (std::size_t i = 0; i < physical_keys.size(); ++i) {
    (*expected)[i].key = (*result)[i].key =
        static_cast<xcb_keycode_t>(physical_keys[i].code + 8);
    (*expected)[i].group = static_cast<std::uint8_t>(source_group);
    (*result)[i].group = static_cast<std::uint8_t>(target_group);
    (*result)[i].shifted = physical_keys[i].shifted;
  }
  if (!resolve_locked_levels(connection, locks, keyboard.num_lock_mask,
                             keyboard.xkb_map_identity, *expected, *result,
                             deadline, false, Translation::None, physical_keys,
                             true))
    return {};
  std::vector<KeyEntry> keys;
  for (std::size_t i = 0; i < physical_keys.size(); ++i)
    keys.emplace_back(physical_keys[i].code, (*result)[i].shifted);
  return keys;
}

int source_group(std::string_view text, int current_group,
                 const KeyboardPlan &keyboard) {
  const auto [cyrillic, letters] = count_letters(text);
  if (letters != 0)
    return cyrillic > letters / 2 ? 1 : 0;
  if (!g_utf8_validate(text.data(), static_cast<gssize>(text.size()), nullptr))
    return current_group;
  std::array<std::size_t, 2> exclusive{};
  while (!text.empty()) {
    const auto length =
        static_cast<std::size_t>(g_utf8_next_char(text.data()) - text.data());
    const auto glyph = text.substr(0, length);
    if (g_unichar_isgraph(g_utf8_get_char(glyph.data()))) {
      const auto contains = [&](std::uint8_t group) {
        return std::ranges::any_of(
            keyboard.alphabet, [&](const Stroke &stroke) {
              return stroke.group == group && stroke.text == glyph;
            });
      };
      const bool english = contains(0), russian = contains(1);
      if (english != russian)
        ++exclusive[russian ? 1 : 0];
    }
    text.remove_prefix(length);
  }
  return exclusive[0] == exclusive[1] ? current_group
                                      : (exclusive[1] > exclusive[0] ? 1 : 0);
}

std::optional<std::string> transform_layout(
    BoundedXcbConnection &connection, const KeyboardPlan &keyboard,
    std::string_view text, int group, std::uint8_t locks, Deadline deadline,
    std::span<const KeyEntry> physical_keys = {}, bool require_physical = false,
    std::vector<KeyEntry> *replacement_keys = nullptr) {
  if (replacement_keys)
    replacement_keys->clear();
  if (!g_utf8_validate(text.data(), static_cast<gssize>(text.size()), nullptr))
    return std::nullopt;
  const auto characters = utf8_codepoint_count(text);
  if (characters > 4096)
    return std::nullopt;
  const auto attempt = [&](bool physical) -> std::optional<std::string> {
    std::vector<Stroke> strokes;
    std::vector<std::optional<std::size_t>> indices;
    std::size_t character = 0;
    for (auto remaining = text; !remaining.empty(); ++character) {
      const auto length = static_cast<std::size_t>(
          g_utf8_next_char(remaining.data()) - remaining.data());
      const auto glyph = remaining.substr(0, length);
      auto found = std::find_if(
          keyboard.alphabet.begin(), keyboard.alphabet.end(),
          [&](const Stroke &stroke) {
            return stroke.group == group && stroke.text == glyph &&
                   (!physical ||
                    stroke.key == physical_keys[character].code + 8);
          });
      if (found == keyboard.alphabet.end() && !physical)
        found = std::find_if(
            keyboard.alphabet.begin(), keyboard.alphabet.end(),
            [&](const Stroke &stroke) { return stroke.text == glyph; });
      if (found == keyboard.alphabet.end()) {
        if (physical)
          return std::nullopt;
        indices.push_back(std::nullopt);
      } else {
        indices.push_back(strokes.size());
        strokes.push_back(*found);
      }
      remaining.remove_prefix(length);
    }
    if (!resolve_locked_levels(
            connection, locks, keyboard.num_lock_mask,
            keyboard.xkb_map_identity, strokes, {}, deadline, false,
            require_physical ? Translation::Exact : Translation::Editor,
            physical ? physical_keys : std::span<const KeyEntry>{}))
      return std::nullopt;
    if (physical && replacement_keys) {
      for (std::size_t i = 0; i < strokes.size(); ++i)
        replacement_keys->emplace_back(physical_keys[i].code,
                                       strokes[i].shifted);
    }
    std::string converted;
    auto remaining = text;
    for (const auto index : indices) {
      const auto length = static_cast<std::size_t>(
          g_utf8_next_char(remaining.data()) - remaining.data());
      converted += index ? std::string_view{strokes[*index].text}
                         : remaining.substr(0, length);
      remaining.remove_prefix(length);
    }
    return converted;
  };
  // A suffix match cannot establish the physical origin of a native range.
  if (!physical_keys.empty() && physical_keys.size() == characters) {
    auto converted = attempt(true);
    if (converted || require_physical)
      return converted;
  }
  if (require_physical)
    return std::nullopt;
  return attempt(false);
}

std::optional<xcb_window_t>
focus(BoundedXcbConnection &connection, Deadline deadline,
      x11_detail::XcbOperationResult *result = nullptr,
      bool retain_on_timeout = false,
      std::optional<xcb_window_t> *observed_focus = nullptr,
      std::uint32_t *request_sequence = nullptr) {
  if (observed_focus != nullptr)
    observed_focus->reset();
  if (request_sequence != nullptr)
    *request_sequence = 0;
  if (!connection.is_open()) {
    if (result != nullptr) {
      *result = x11_detail::XcbOperationResult::ConnectionFailed;
    }
    return std::nullopt;
  }
  const auto sequence = xcb_get_input_focus(connection.get()).sequence;
  if (request_sequence != nullptr)
    *request_sequence = static_cast<std::uint32_t>(sequence);
  auto value = retain_on_timeout ? read_reply<xcb_get_input_focus_reply_t>(
                                       connection, sequence, deadline, result)
                                 : reply<xcb_get_input_focus_reply_t>(
                                       connection, sequence, deadline, result);
  if (value && observed_focus != nullptr)
    *observed_focus = value->focus;
  if (!value || value->focus == XCB_WINDOW_NONE ||
      value->focus == XCB_INPUT_FOCUS_POINTER_ROOT) {
    return std::nullopt;
  }
  return value->focus;
}

struct IdleKeyboardState {
  int group;
  std::uint8_t locked_mods;
  bool operator==(const IdleKeyboardState &) const = default;
};

struct KeyboardStateSnapshot {
  int group;
  std::uint8_t mods;
  std::uint8_t base_mods;
  std::uint8_t latched_mods;
  std::uint8_t locked_mods;
  std::int16_t base_group;
  std::int16_t latched_group;
  std::uint16_t pointer_buttons;
};

std::optional<IdleKeyboardState>
idle_layout(BoundedXcbConnection &connection, std::uint8_t allowed_locks,
            Deadline deadline, x11_detail::XcbOperationResult *result = nullptr,
            KeyboardStateSnapshot *snapshot = nullptr,
            bool retain_on_timeout = false,
            std::uint32_t *request_sequence = nullptr) {
  if (request_sequence != nullptr) {
    *request_sequence = 0;
  }
  if (!connection.is_open()) {
    if (result != nullptr) {
      *result = x11_detail::XcbOperationResult::ConnectionFailed;
    }
    return std::nullopt;
  }
  const auto sequence =
      xcb_xkb_get_state(connection.get(), XCB_XKB_ID_USE_CORE_KBD).sequence;
  auto state = retain_on_timeout
                   ? read_reply<xcb_xkb_get_state_reply_t>(connection, sequence,
                                                           deadline, result)
                   : reply<xcb_xkb_get_state_reply_t>(connection, sequence,
                                                      deadline, result);
  if (state && snapshot != nullptr) {
    *snapshot = KeyboardStateSnapshot{state->group,        state->mods,
                                      state->baseMods,     state->latchedMods,
                                      state->lockedMods,   state->baseGroup,
                                      state->latchedGroup, state->ptrBtnState};
  }
  if (!state || (state->mods & ~allowed_locks) != 0 || state->baseMods != 0 ||
      state->latchedMods != 0 || (state->lockedMods & ~allowed_locks) != 0 ||
      state->baseGroup != 0 || state->latchedGroup != 0 || state->group > 1 ||
      state->ptrBtnState != 0) {
    return std::nullopt;
  }
  if (request_sequence != nullptr) {
    *request_sequence = static_cast<std::uint32_t>(sequence);
  }
  return IdleKeyboardState{state->group, state->lockedMods};
}

struct RawKeyEvent {
  std::uint16_t event_type = 0;
  std::uint32_t detail = 0;
  std::uint32_t full_sequence = 0;
};

struct ExpectedRawKey {
  std::uint16_t event_type = 0;
  std::uint32_t detail = 0;
  std::optional<std::uint32_t> full_sequence;
};

enum class RawKeyHistoryResult { Clear, Foreign, Incomplete, Failed };

bool is_e2e_layout_key(std::uint32_t detail) noexcept {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  return detail == KEY_LEFTCTRL + 8U || detail == KEY_GRAVE + 8U ||
         detail == KEY_RIGHTCTRL + 8U || detail == KEY_LEFTALT + 8U ||
         detail == KEY_BACKSLASH + 8U;
#else
  (void)detail;
  return false;
#endif
}

bool match_expected_raw_key(const RawKeyEvent &event,
                            std::span<const ExpectedRawKey> expected,
                            std::size_t &matched) noexcept {
  if (matched >= expected.size()) {
    return false;
  }
  const auto &want = expected[matched];
  if (event.event_type != want.event_type || event.detail != want.detail ||
      (want.full_sequence && event.full_sequence != *want.full_sequence)) {
    return false;
  }
  ++matched;
  return true;
}

#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
RawKeyHistoryResult
validate_raw_key_sequence(std::span<const RawKeyEvent> events,
                          std::span<const ExpectedRawKey> expected) noexcept {
  std::size_t matched = 0;
  for (const auto &event : events) {
    if (!match_expected_raw_key(event, expected, matched)) {
      return RawKeyHistoryResult::Foreign;
    }
  }
  return matched == expected.size() ? RawKeyHistoryResult::Clear
                                    : RawKeyHistoryResult::Incomplete;
}

void verify_paste_raw_key_matcher_once() noexcept {
  static const bool verified = [] {
    const std::array<ExpectedRawKey, 4> chord{{
        {XCB_INPUT_RAW_KEY_PRESS, kControl, 10U},
        {XCB_INPUT_RAW_KEY_PRESS, kPaste, 11U},
        {XCB_INPUT_RAW_KEY_RELEASE, kPaste, 12U},
        {XCB_INPUT_RAW_KEY_RELEASE, kControl, 13U},
    }};
    const std::array<RawKeyEvent, 4> exact{{
        {XCB_INPUT_RAW_KEY_PRESS, kControl, 10U},
        {XCB_INPUT_RAW_KEY_PRESS, kPaste, 11U},
        {XCB_INPUT_RAW_KEY_RELEASE, kPaste, 12U},
        {XCB_INPUT_RAW_KEY_RELEASE, kControl, 13U},
    }};
    const std::array<RawKeyEvent, 6> before_chord{{
        {XCB_INPUT_RAW_KEY_PRESS, kBackspace, 9U},
        {XCB_INPUT_RAW_KEY_RELEASE, kBackspace, 9U},
        exact[0],
        exact[1],
        exact[2],
        exact[3],
    }};
    const std::array<RawKeyEvent, 6> interleaved{{
        exact[0],
        {XCB_INPUT_RAW_KEY_PRESS, kBackspace, 10U},
        {XCB_INPUT_RAW_KEY_RELEASE, kBackspace, 10U},
        exact[1],
        exact[2],
        exact[3],
    }};
    const std::array<RawKeyEvent, 6> after_chord{{
        exact[0],
        exact[1],
        exact[2],
        exact[3],
        {XCB_INPUT_RAW_KEY_PRESS, kBackspace, 13U},
        {XCB_INPUT_RAW_KEY_RELEASE, kBackspace, 13U},
    }};
    const std::array<RawKeyEvent, 4> wrong_order{{
        exact[0],
        exact[1],
        exact[3],
        exact[2],
    }};
    const std::array<RawKeyEvent, 4> wrong_seq{{
        {XCB_INPUT_RAW_KEY_PRESS, kControl, 99U},
        exact[1],
        exact[2],
        exact[3],
    }};
    const std::array<RawKeyEvent, 3> missing_release{{
        exact[0],
        exact[1],
        exact[2],
    }};
    const std::array<RawKeyEvent, 1> extra_after{{
        {XCB_INPUT_RAW_KEY_PRESS, kBackspace, 14U},
    }};
    const bool ok =
        validate_raw_key_sequence(exact, chord) == RawKeyHistoryResult::Clear &&
        validate_raw_key_sequence(before_chord, chord) ==
            RawKeyHistoryResult::Foreign &&
        validate_raw_key_sequence(interleaved, chord) ==
            RawKeyHistoryResult::Foreign &&
        validate_raw_key_sequence(after_chord, chord) ==
            RawKeyHistoryResult::Foreign &&
        validate_raw_key_sequence(wrong_order, chord) ==
            RawKeyHistoryResult::Foreign &&
        validate_raw_key_sequence(wrong_seq, chord) ==
            RawKeyHistoryResult::Foreign &&
        validate_raw_key_sequence(missing_release, chord) ==
            RawKeyHistoryResult::Incomplete &&
        validate_raw_key_sequence({}, chord) ==
            RawKeyHistoryResult::Incomplete &&
        validate_raw_key_sequence({}, {}) == RawKeyHistoryResult::Clear &&
        validate_raw_key_sequence(extra_after, {}) ==
            RawKeyHistoryResult::Foreign;
    if (!ok) {
      std::abort();
    }
    return true;
  }();
  (void)verified;
}
#endif

class KeyboardBinding {
public:
  bool subscribe(BoundedXcbConnection &connection, Deadline deadline) {
    if (invalidated_ || !connection.is_open()) {
      invalidated_ = true;
      return false;
    }
    const auto *xkb = xcb_get_extension_data(connection.get(), &xcb_xkb_id);
    if (xkb == nullptr || xkb->present == 0) {
      invalidated_ = true;
      return false;
    }
    constexpr std::uint16_t kMapEvents =
        XCB_XKB_EVENT_TYPE_NEW_KEYBOARD_NOTIFY | XCB_XKB_EVENT_TYPE_MAP_NOTIFY |
        XCB_XKB_EVENT_TYPE_STATE_NOTIFY;
    constexpr std::uint16_t kAllMapParts =
        XCB_XKB_MAP_PART_KEY_TYPES | XCB_XKB_MAP_PART_KEY_SYMS |
        XCB_XKB_MAP_PART_MODIFIER_MAP | XCB_XKB_MAP_PART_EXPLICIT_COMPONENTS |
        XCB_XKB_MAP_PART_KEY_ACTIONS | XCB_XKB_MAP_PART_KEY_BEHAVIORS |
        XCB_XKB_MAP_PART_VIRTUAL_MODS | XCB_XKB_MAP_PART_VIRTUAL_MOD_MAP;
    if (!checked(connection,
                 xcb_xkb_select_events_checked(
                     connection.get(), XCB_XKB_ID_USE_CORE_KBD, kMapEvents, 0,
                     kMapEvents, kAllMapParts, kAllMapParts, nullptr),
                 deadline)) {
      invalidated_ = true;
      return false;
    }
    buffered_raw_keys_.clear();
    xinput_opcode_ = 0;
    focus_window_ = XCB_WINDOW_NONE;
    focus_lost_ = false;
    focus_fence_sequence_.reset();
    state_fence_sequence_.reset();
    latest_state_change_sequence_.reset();
    latest_raw_key_sequence_.reset();
    end_continuous_strokes();
    connection_ = connection.get();
    xkb_first_event_ = xkb->first_event;
    subscribed_ = true;
    return true;
  }

  bool subscribe_focus(BoundedXcbConnection &connection,
                       xcb_window_t focus_window, Deadline deadline) {
    if (invalidated_ || !subscribed_ || !connection.is_open() ||
        connection.get() != connection_ || focus_window == XCB_WINDOW_NONE ||
        focus_window == XCB_INPUT_FOCUS_POINTER_ROOT) {
      invalidated_ = true;
      return false;
    }
    const std::uint32_t mask = XCB_EVENT_MASK_FOCUS_CHANGE;
    const auto cookie = xcb_change_window_attributes_checked(
        connection.get(), focus_window, XCB_CW_EVENT_MASK, &mask);
    if (!checked(connection, cookie, deadline)) {
      invalidated_ = true;
      return false;
    }
    focus_window_ = focus_window;
    focus_lost_ = false;
    focus_fence_sequence_ = static_cast<std::uint32_t>(cookie.sequence);
    return true;
  }

  void bind_xinput(std::uint8_t opcode, std::uint32_t selection_sequence) noexcept {
    xinput_opcode_ = opcode;
    // Later keyboard state reads refresh idle state without moving this fence.
    continuous_stroke_fence_ = selection_sequence;
  }
  [[nodiscard]] std::uint8_t xinput_opcode() const noexcept {
    return xinput_opcode_;
  }
  [[nodiscard]] bool invalidated() const noexcept { return invalidated_; }
  [[nodiscard]] bool focus_lost() const noexcept { return focus_lost_; }
  [[nodiscard]] bool intervening_input_rejected() const noexcept {
    return intervening_input_rejected_;
  }
  void confirm_keyboard_state(const BoundedXcbConnection &connection,
                              std::uint32_t state_sequence) noexcept {
    if (!subscribed_ || !connection.is_open() ||
        connection.get() != connection_) {
      return;
    }
    state_fence_sequence_ = state_sequence;
  }
  [[nodiscard]] bool has_intervening_input() const noexcept {
    if (!state_fence_sequence_) {
      return false;
    }
    return (latest_state_change_sequence_ &&
            sequence_at_or_after(*latest_state_change_sequence_,
                                 *state_fence_sequence_)) ||
           (latest_raw_key_sequence_ &&
            sequence_at_or_after(*latest_raw_key_sequence_,
                                 *state_fence_sequence_));
  }
  bool admit_tap(BoundedXcbConnection &connection,
                 Deadline limit = Deadline::max()) {
    if (xinput_opcode_ == 0 || intervening_input_rejected_) {
      return false;
    }
    if (has_intervening_input()) {
      intervening_input_rejected_ = true;
      return false;
    }
    if (Clock::now() >= limit) {
      return false;
    }
    if (!poll_valid(connection, limit)) {
      if (has_intervening_input()) {
        intervening_input_rejected_ = true;
      }
      return false;
    }
    if (Clock::now() >= limit) {
      return false;
    }
    if (!state_fence_sequence_ || has_intervening_input()) {
      if (has_intervening_input()) {
        intervening_input_rejected_ = true;
      }
      return false;
    }
    if (!continuous_stroke_fence_ ||
        matched_stroke_keys_ != expected_stroke_keys_ ||
        intervening_input_rejected_) {
      intervening_input_rejected_ = true;
      return false;
    }
    expected_stroke_keys_ = matched_stroke_keys_ = 0;
    return true;
  }
  void expect_stroke_key(std::uint8_t type, xcb_keycode_t key,
                         std::uint32_t sequence) {
    if (continuous_stroke_fence_) {
      stroke_keys_[expected_stroke_keys_++] = {
          static_cast<std::uint16_t>(type == XCB_KEY_PRESS
                                         ? XCB_INPUT_RAW_KEY_PRESS
                                         : XCB_INPUT_RAW_KEY_RELEASE),
          key, sequence};
    }
  }
  void end_continuous_strokes() noexcept {
    continuous_stroke_fence_.reset();
    expected_stroke_keys_ = matched_stroke_keys_ = 0;
    layout_raw_key_window_ = false;
  }
  [[nodiscard]] bool continuous_strokes() const noexcept {
    return continuous_stroke_fence_.has_value();
  }
  void set_layout_raw_key_window(bool active) noexcept {
    layout_raw_key_window_ = active;
  }
  bool drain_focus_transition(BoundedXcbConnection &connection,
                              Deadline limit = Deadline::max(),
                              bool *observation_expired = nullptr) {
    return poll_events(connection, limit, true, nullptr, observation_expired);
  }

  bool confirm_focus_at(BoundedXcbConnection &connection,
                        std::uint32_t focus_sequence,
                        Deadline limit = Deadline::max(),
                        bool *observation_expired = nullptr) {
    if (invalidated_ || !subscribed_ || !connection.is_open() ||
        connection.get() != connection_) {
      invalidated_ = true;
      return false;
    }
    focus_fence_sequence_ = focus_sequence;
    focus_lost_ = false;
    return poll_valid(connection, limit, nullptr, observation_expired);
  }

  bool poll_valid(BoundedXcbConnection &connection,
                  Deadline limit = Deadline::max(),
                  bool *settlement_expired = nullptr,
                  bool *observation_expired = nullptr) {
    return poll_events(connection, limit, false, settlement_expired,
                       observation_expired);
  }

  RawKeyHistoryResult observe_raw_keys(
      BoundedXcbConnection &connection, Deadline deadline, bool validate,
      std::span<const ExpectedRawKey> expected_keys = {},
      bool allow_e2e_layout_keys = true) noexcept {
    if (invalidated_ || !subscribed_ || !connection.is_open() ||
        connection.get() != connection_) {
      invalidated_ = true;
      return RawKeyHistoryResult::Failed;
    }
    if (focus_lost_) {
      return RawKeyHistoryResult::Failed;
    }
    if (intervening_input_rejected_) {
      return RawKeyHistoryResult::Foreign;
    }
    const auto observation_deadline =
        std::min(deadline, Clock::now() + kRawKeyObservationBudget);
    std::size_t matched = 0;
    std::size_t count = 0;
    while (!buffered_raw_keys_.empty()) {
      if (count >= kMaxRawKeyEvents || Clock::now() >= observation_deadline) {
        invalidated_ = true;
        return RawKeyHistoryResult::Incomplete;
      }
      const RawKeyEvent raw = buffered_raw_keys_.front();
      buffered_raw_keys_.pop_front();
      record_raw_key(raw);
      ++count;
      if (validate &&
          !(allow_e2e_layout_keys && is_e2e_layout_key(raw.detail)) &&
          !match_expected_raw_key(raw, expected_keys, matched)) {
        return RawKeyHistoryResult::Foreign;
      }
    }
    for (; count < kMaxRawKeyEvents; ++count) {
      if (Clock::now() >= observation_deadline) {
        invalidated_ = true;
        return RawKeyHistoryResult::Incomplete;
      }
      auto *event = xcb_poll_for_event(connection.get());
      if (event == nullptr) {
        if (xcb_connection_has_error(connection.get()) != 0) {
          invalidated_ = true;
          return RawKeyHistoryResult::Failed;
        }
        return matched_stroke_keys_ == expected_stroke_keys_ &&
                       (!validate || matched == expected_keys.size())
                   ? RawKeyHistoryResult::Clear
                   : RawKeyHistoryResult::Incomplete;
      }
      const bool button = reject_raw_button(event);
      const bool invalid = is_invalidation_event(event);
      const bool lost_focus = !invalid && is_focus_out_event(event);
      const auto state_change =
          invalid || lost_focus ? std::nullopt : extract_state_change(event);
      const auto raw =
          invalid || lost_focus ? std::nullopt : extract_raw_key(event);
      std::free(event);
      if (button) {
        return RawKeyHistoryResult::Foreign;
      }
      if (invalid) {
        invalidated_ = true;
        return RawKeyHistoryResult::Failed;
      }
      if (lost_focus) {
        focus_lost_ = true;
        return RawKeyHistoryResult::Failed;
      }
      if (state_change) {
        record_state_change(*state_change);
      }
      if (raw) {
        if (continuous_strokes()) {
          if (consume_continuous_raw_key(*raw))
            continue;
          intervening_input_rejected_ = true;
          return RawKeyHistoryResult::Foreign;
        }
        record_raw_key(*raw);
        if (validate &&
            !(allow_e2e_layout_keys && is_e2e_layout_key(raw->detail)) &&
            !match_expected_raw_key(*raw, expected_keys, matched)) {
          return RawKeyHistoryResult::Foreign;
        }
      }
    }
    invalidated_ = true;
    return RawKeyHistoryResult::Incomplete;
  }

private:
  [[nodiscard]] static bool
  sequence_at_or_after(std::uint32_t sequence, std::uint32_t fence) noexcept {
    return static_cast<std::int32_t>(sequence - fence) >= 0;
  }

  void record_state_change(std::uint32_t sequence) noexcept {
    if (!latest_state_change_sequence_ ||
        sequence_at_or_after(sequence, *latest_state_change_sequence_)) {
      latest_state_change_sequence_ = sequence;
    }
  }

  void record_raw_key(const RawKeyEvent &raw) noexcept {
    if (!latest_raw_key_sequence_ ||
        sequence_at_or_after(raw.full_sequence, *latest_raw_key_sequence_)) {
      latest_raw_key_sequence_ = raw.full_sequence;
    }
  }

  bool consume_continuous_raw_key(const RawKeyEvent &raw) noexcept {
    if (!continuous_stroke_fence_)
      return false;
    return !sequence_at_or_after(raw.full_sequence, *continuous_stroke_fence_) ||
           match_expected_raw_key(
               raw, std::span{stroke_keys_}.first(expected_stroke_keys_),
               matched_stroke_keys_) ||
           (layout_raw_key_window_ && is_e2e_layout_key(raw.detail));
  }

  bool reject_raw_button(const xcb_generic_event_t *event) noexcept {
    if (xinput_opcode_ == 0 || (event->response_type & 0x7fU) != XCB_GE_GENERIC)
      return false;
    const auto *generic =
        reinterpret_cast<const xcb_ge_generic_event_t *>(event);
    if (generic->extension != xinput_opcode_ ||
        (generic->event_type != XCB_INPUT_RAW_BUTTON_PRESS &&
         generic->event_type != XCB_INPUT_RAW_BUTTON_RELEASE))
      return false;
    intervening_input_rejected_ = true;
    return true;
  }

  bool poll_events(BoundedXcbConnection &connection, Deadline limit,
                   bool ignore_focus_out, bool *settlement_expired,
                   bool *observation_expired) {
    if (settlement_expired)
      *settlement_expired = false;
    if (observation_expired)
      *observation_expired = false;
    if (invalidated_ || !subscribed_ || !connection.is_open() ||
        connection.get() != connection_) {
      invalidated_ = true;
      return false;
    }
    if (ignore_focus_out) {
      focus_lost_ = false;
    } else if (focus_lost_) {
      return false;
    }
    if (intervening_input_rejected_) {
      return false;
    }
    const auto budget_deadline = Clock::now() + kRawKeyObservationBudget;
    for (std::size_t count = 0; count < kMaxRawKeyEvents; ++count) {
      const auto now = Clock::now();
      if (now >= budget_deadline) {
        invalidated_ = true;
        return false;
      }
      const bool expired = now >= limit;
      if (expired && !settlement_expired && !observation_expired) {
        return false;
      }
      // Check events already read alongside a reply without extending the poll.
      auto *event = expired ? xcb_poll_for_queued_event(connection.get())
                            : xcb_poll_for_event(connection.get());
      if (event == nullptr) {
        if (xcb_connection_has_error(connection.get()) != 0) {
          invalidated_ = true;
          return false;
        }
        if (settlement_expired) {
          if (has_intervening_input())
            return false;
          *settlement_expired = expired;
        }
        if (observation_expired)
          *observation_expired = expired;
        return !expired;
      }
      const bool button = reject_raw_button(event);
      const bool invalid = is_invalidation_event(event);
      const bool lost_focus =
          !invalid && !ignore_focus_out && is_focus_out_event(event);
      const auto state_change =
          invalid || lost_focus ? std::nullopt : extract_state_change(event);
      const auto raw =
          invalid || lost_focus ? std::nullopt : extract_raw_key(event);
      std::free(event);
      if (button) {
        return false;
      }
      if (invalid) {
        invalidated_ = true;
        return false;
      }
      if (lost_focus) {
        focus_lost_ = true;
        return false;
      }
      if (state_change) {
        record_state_change(*state_change);
      }
      if (raw) {
        if (continuous_strokes()) {
          if (!consume_continuous_raw_key(*raw)) {
            intervening_input_rejected_ = true;
            return false;
          }
          continue;
        }
        record_raw_key(*raw);
        if (buffered_raw_keys_.size() >= kMaxRawKeyEvents) {
          invalidated_ = true;
          return false;
        }
        buffered_raw_keys_.push_back(*raw);
      }
    }
    invalidated_ = true;
    return false;
  }

  [[nodiscard]] bool
  is_invalidation_event(const xcb_generic_event_t *event) const noexcept {
    if (event->response_type == 0) {
      return true;
    }
    const auto type = static_cast<std::uint8_t>(event->response_type & 0x7fU);
    if (type == xkb_first_event_) {
      const auto *xkb_event =
          reinterpret_cast<const xcb_xkb_map_notify_event_t *>(event);
      return xkb_event->xkbType == XCB_XKB_MAP_NOTIFY ||
             xkb_event->xkbType == XCB_XKB_NEW_KEYBOARD_NOTIFY;
    }
    if (type == XCB_MAPPING_NOTIFY) {
      const auto *mapping =
          reinterpret_cast<const xcb_mapping_notify_event_t *>(event);
      return mapping->request == XCB_MAPPING_KEYBOARD ||
             mapping->request == XCB_MAPPING_MODIFIER;
    }
    return false;
  }

  [[nodiscard]] bool
  is_focus_out_event(const xcb_generic_event_t *event) const noexcept {
    if (focus_window_ == XCB_WINDOW_NONE) {
      return false;
    }
    const auto type = static_cast<std::uint8_t>(event->response_type & 0x7fU);
    if (type != XCB_FOCUS_OUT) {
      return false;
    }
    const auto *focus_out =
        reinterpret_cast<const xcb_focus_out_event_t *>(event);
    if (focus_out->event != focus_window_) {
      return false;
    }
    if (focus_fence_sequence_ &&
        !sequence_at_or_after(event->full_sequence, *focus_fence_sequence_)) {
      return false;
    }
    return true;
  }

  [[nodiscard]] std::optional<std::uint32_t>
  extract_state_change(const xcb_generic_event_t *event) const noexcept {
    if (xkb_first_event_ == 0) {
      return std::nullopt;
    }
    const auto type = static_cast<std::uint8_t>(event->response_type & 0x7fU);
    if (type != xkb_first_event_) {
      return std::nullopt;
    }
    const auto *xkb_event =
        reinterpret_cast<const xcb_xkb_state_notify_event_t *>(event);
    if (xkb_event->xkbType != XCB_XKB_STATE_NOTIFY) {
      return std::nullopt;
    }
    constexpr std::uint16_t kTrackedStateChanges =
        XCB_XKB_STATE_PART_MODIFIER_STATE | XCB_XKB_STATE_PART_MODIFIER_BASE |
        XCB_XKB_STATE_PART_MODIFIER_LATCH | XCB_XKB_STATE_PART_MODIFIER_LOCK |
        XCB_XKB_STATE_PART_GROUP_STATE | XCB_XKB_STATE_PART_GROUP_BASE |
        XCB_XKB_STATE_PART_GROUP_LATCH | XCB_XKB_STATE_PART_GROUP_LOCK |
        XCB_XKB_STATE_PART_POINTER_BUTTONS;
    if ((xkb_event->changed & kTrackedStateChanges) == 0) {
      return std::nullopt;
    }
    return event->full_sequence;
  }

  [[nodiscard]] std::optional<RawKeyEvent>
  extract_raw_key(const xcb_generic_event_t *event) const noexcept {
    if (xinput_opcode_ == 0) {
      return std::nullopt;
    }
    const auto type = static_cast<std::uint8_t>(event->response_type & 0x7fU);
    if (type != XCB_GE_GENERIC) {
      return std::nullopt;
    }
    const auto *generic =
        reinterpret_cast<const xcb_ge_generic_event_t *>(event);
    if (generic->extension != xinput_opcode_ ||
        (generic->event_type != XCB_INPUT_RAW_KEY_PRESS &&
         generic->event_type != XCB_INPUT_RAW_KEY_RELEASE)) {
      return std::nullopt;
    }
    const auto *raw =
        reinterpret_cast<const xcb_input_raw_key_press_event_t *>(event);
    return RawKeyEvent{generic->event_type, raw->detail, raw->full_sequence};
  }

  xcb_connection_t *connection_ = nullptr;
  std::uint8_t xkb_first_event_ = 0;
  std::uint8_t xinput_opcode_ = 0;
  bool subscribed_ = false;
  bool invalidated_ = false;
  xcb_window_t focus_window_ = XCB_WINDOW_NONE;
  bool focus_lost_ = false;
  std::optional<std::uint32_t> focus_fence_sequence_;
  std::optional<std::uint32_t> state_fence_sequence_;
  std::optional<std::uint32_t> latest_state_change_sequence_;
  std::optional<std::uint32_t> latest_raw_key_sequence_;
  std::optional<std::uint32_t> continuous_stroke_fence_;
  std::array<ExpectedRawKey, 6> stroke_keys_{};
  std::size_t expected_stroke_keys_ = 0;
  std::size_t matched_stroke_keys_ = 0;
  bool intervening_input_rejected_ = false;
  bool layout_raw_key_window_ = false;
  std::deque<RawKeyEvent> buffered_raw_keys_;
};

std::optional<IdleKeyboardState>
idle_layout(BoundedXcbConnection &connection, KeyboardBinding &keyboard_binding,
            std::uint8_t allowed_locks, Deadline deadline,
            x11_detail::XcbOperationResult *result = nullptr,
            KeyboardStateSnapshot *snapshot = nullptr,
            bool retain_on_timeout = false) {
  std::uint32_t state_sequence = 0;
  const auto state =
      idle_layout(connection, allowed_locks, deadline, result, snapshot,
                  retain_on_timeout, &state_sequence);
  if (state) {
    keyboard_binding.confirm_keyboard_state(connection, state_sequence);
  }
  return state;
}

bool tap(BoundedXcbConnection &connection, KeyboardBinding &keyboard_binding,
         xcb_keycode_t key, bool shifted,
         Deadline deadline, bool control = false, bool *queued = nullptr,
         std::array<std::uint32_t, 6> *sequences = nullptr,
         std::size_t *sequence_count = nullptr,
         const xcb_client_message_event_t *dispatch_marker = nullptr,
         Deadline admit_until = Deadline::max(), bool replay_stroke = false,
         const WordEditor::InputIdleFunction *admit_terminal = nullptr) {
  if (queued != nullptr) {
    *queued = false;
  }
  if (sequence_count != nullptr) {
    *sequence_count = 0;
  }
  if (!connection.is_open() ||
      (!admit_terminal && dispatch_marker != nullptr &&
       dispatch_marker->window == XCB_WINDOW_NONE)) {
    return false;
  }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  if (replay_stroke) {
    punto_e2e_replay_boundary(false);
  }
#else
  (void)replay_stroke;
#endif
  const auto admit_deadline = std::min(deadline, admit_until);
  if (!connection.is_open() ||
      !(admit_terminal ? (*admit_terminal)(admit_deadline)
                       : keyboard_binding.admit_tap(connection, admit_deadline)) ||
      (dispatch_marker != nullptr && dispatch_marker->window == XCB_WINDOW_NONE)) {
    return false;
  }
  std::array<xcb_void_cookie_t, 6> cookies{};
  std::size_t used = 0;
  std::optional<xcb_void_cookie_t> marker_cookie;
  std::size_t marker_after_index = 0;
  const auto send = [&](std::uint8_t type, xcb_keycode_t code) {
    const auto cookie = xcb_test_fake_input_checked(
        connection.get(), type, code, XCB_CURRENT_TIME, XCB_WINDOW_NONE, 0, 0, 0);
    cookies[used++] = cookie;
    keyboard_binding.expect_stroke_key(type, code, cookie.sequence);
  };
  // Queue each complete stroke, including modifier release, before flushing.
  if (control) {
    send(XCB_KEY_PRESS, kControl);
  }
  if (shifted) {
    send(XCB_KEY_PRESS, kShift);
  }
  send(XCB_KEY_PRESS, key);
  if (dispatch_marker != nullptr) {
    std::array<char, sizeof(xcb_send_event_request_t::event)> bytes{};
    static_assert(sizeof(*dispatch_marker) <= bytes.size());
    std::memcpy(bytes.data(), dispatch_marker, sizeof(*dispatch_marker));
    marker_after_index = used - 1;
    marker_cookie = xcb_send_event_checked(
        connection.get(), 0, dispatch_marker->window, XCB_EVENT_MASK_NO_EVENT,
        bytes.data());
  }
  send(XCB_KEY_RELEASE, key);
  if (shifted) {
    send(XCB_KEY_RELEASE, kShift);
  }
  if (control) {
    send(XCB_KEY_RELEASE, kControl);
  }
  if (sequences != nullptr) {
    for (std::size_t i = 0; i < used; ++i) {
      (*sequences)[i] = static_cast<std::uint32_t>(cookies[i].sequence);
    }
  }
  if (sequence_count != nullptr) {
    *sequence_count = used;
  }
  if (queued != nullptr) {
    *queued = true;
  }
  for (std::size_t i = 0; i < used; ++i) {
    if (!checked(connection, cookies[i], deadline)) {
      return false;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (replay_stroke && i == 0) {
      punto_e2e_replay_boundary(true);
    }
#endif
    if (marker_cookie && i == marker_after_index &&
        !checked(connection, *marker_cookie, deadline)) {
      return false;
    }
  }
  return true;
}

bool same_selection(const SelectionRead &left, const SelectionRead &right) {
  return left.identity() == right.identity() && left.text == right.text;
}

std::optional<std::uint32_t> application_pid(BoundedXcbConnection &connection,
                                             xcb_window_t window,
                                             Deadline deadline) {
  xcb_prefetch_extension_data(connection.get(), &xcb_res_id);
  const auto barrier = reply<xcb_get_input_focus_reply_t>(
      connection, xcb_get_input_focus(connection.get()).sequence, deadline);
  if (!barrier)
    return std::nullopt;
  const auto *extension = xcb_get_extension_data(connection.get(), &xcb_res_id);
  if (!extension || !extension->present)
    return std::nullopt;
  auto version = reply<xcb_res_query_version_reply_t>(
      connection, xcb_res_query_version(connection.get(), 1, 2).sequence,
      deadline);
  if (!version || version->server_major < 1 ||
      (version->server_major == 1 && version->server_minor < 2))
    return std::nullopt;
  const xcb_res_client_id_spec_t spec{window,
                                      XCB_RES_CLIENT_ID_MASK_LOCAL_CLIENT_PID};
  auto result = reply<xcb_res_query_client_ids_reply_t>(
      connection, xcb_res_query_client_ids(connection.get(), 1, &spec).sequence,
      deadline);
  if (!result || result->num_ids != 1 || result->length > 16)
    return std::nullopt;
  const auto value = xcb_res_query_client_ids_ids_iterator(result.get());
  if (value.rem != 1 ||
      value.data->spec.mask != XCB_RES_CLIENT_ID_MASK_LOCAL_CLIENT_PID ||
      xcb_res_client_id_value_value_length(value.data) != 1)
    return std::nullopt;
  const auto pid = *xcb_res_client_id_value_value(value.data);
  return pid > 0 ? std::optional{pid} : std::nullopt;
}

bool same_selection_identity(const SelectionRead &left,
                             const SelectionRead &right) {
  return left.identity() == right.identity();
}

bool terminal_text(std::string_view text) {
  if (!g_utf8_validate(text.data(), static_cast<gssize>(text.size()),
                       nullptr)) {
    return false;
  }
  for (const char *cursor = text.data(); cursor < text.data() + text.size();
       cursor = g_utf8_next_char(cursor)) {
    if (g_unichar_iscntrl(g_utf8_get_char(cursor))) {
      return false;
    }
  }
  return true;
}

std::optional<Deadline>
observation_valid_until(std::uint64_t observed_us, Deadline limit,
                        Clock::duration validity = kSelectionClientSettle,
                        bool *expired = nullptr) {
  if (expired != nullptr) {
    *expired = false;
  }
  if (validity <= Clock::duration::zero()) {
    return std::nullopt;
  }
  const auto max_observed_us = static_cast<std::uint64_t>(
      std::chrono::duration_cast<std::chrono::microseconds>(
          (Deadline::max() - validity).time_since_epoch())
          .count());
  if (observed_us == 0 || observed_us > max_observed_us) {
    return std::nullopt;
  }
  const Deadline observed_at{std::chrono::duration_cast<Clock::duration>(
      std::chrono::microseconds{
          static_cast<std::chrono::microseconds::rep>(observed_us)})};
  const auto now = Clock::now();
  if (observed_at > now) {
    return std::nullopt;
  }
  if (observed_at >= limit) {
    if (expired != nullptr) {
      *expired = true;
    }
    return std::nullopt;
  }
  const auto valid_until = std::min(limit, observed_at + validity);
  if (now >= valid_until) {
    if (expired != nullptr) {
      *expired = true;
    }
    return std::nullopt;
  }
  return valid_until;
}

std::optional<Deadline>
bounded_admit_until(Deadline started_at, Deadline limit,
                    Clock::duration validity = kSelectionClientSettle,
                    bool *expired = nullptr) {
  if (expired != nullptr) {
    *expired = false;
  }
  if (validity <= Clock::duration::zero() ||
      started_at > Deadline::max() - validity) {
    return std::nullopt;
  }
  const auto now = Clock::now();
  if (started_at > now) {
    return std::nullopt;
  }
  if (started_at >= limit) {
    if (expired != nullptr) {
      *expired = true;
    }
    return std::nullopt;
  }
  const auto valid_until = std::min(limit, started_at + validity);
  if (now >= valid_until) {
    if (expired != nullptr) {
      *expired = true;
    }
    return std::nullopt;
  }
  return valid_until;
}

} // namespace

struct WordEditor::PendingPaste {
  SelectionSnapshot previous;
  PayloadPublication publication;
  std::uint64_t generation = 0;
  std::optional<PasteReceiptToken> receipt;
  Deadline edit_block_deadline{};
  std::optional<Deadline> receipt_quiet_deadline;
  std::optional<Deadline> receipt_restore_deadline;
  std::uint64_t request_sequence = 0;
  bool restore_admitted = false;
  bool uncertain_restore = false;
  std::optional<Deadline> restore_only_at;
  Deadline retirement_deadline{};

  [[nodiscard]] bool waiting_for_delivery() const noexcept {
    return !restore_only_at && receipt && !receipt_quiet_deadline &&
           Clock::now() < edit_block_deadline;
  }
};

struct WordEditor::RetainedWordSelection {
  SelectionRead selection;
  xcb_window_t focus_window = XCB_WINDOW_NONE;
  std::uint64_t session_generation = 0;
  std::uint64_t fresh_text_input_after = 0;
  bool requires_fresh_text_input = false;
  std::string editor_token;
  std::pair<std::string, std::string> editor_child;
};

struct WordEditor::RevokedWordContext {
  xcb_window_t focus_window = XCB_WINDOW_NONE;
  std::uint64_t session_generation = 0;
  std::uint64_t text_input_sequence = 0;
  std::pair<std::string, std::string> editor_child;
};

WordEditor::WordEditor(
    X11Session &session, WaitFunction wait, InputIdleFunction input_idle,
    std::function<bool(const PrintableKeys &)> can_complete_space,
    std::function<bool(std::chrono::steady_clock::time_point, int, short)>
        wait_peer)
    : session_(session), wait_(std::move(wait)),
      input_idle_(std::move(input_idle)),
      can_complete_space_(std::move(can_complete_space)),
      wait_peer_(std::move(wait_peer)),
      desktop_layout_(std::make_unique<DesktopLayoutClient>()) {}

WordEditor::~WordEditor() = default;

bool WordEditor::busy() const noexcept {
  return has_pending_paste() &&
         (pending_->uncertain_restore || pending_->restore_only_at ||
          pending_->waiting_for_delivery());
}

bool WordEditor::has_pending_paste() const noexcept {
  // Keep the origin and queued gesture pinned during a transient restore.
  // Only clipboard maintenance may outlive the original transaction.
  return pending_ && (pending_->uncertain_restore || !pending_->restore_only_at ||
                      Clock::now() < pending_->retirement_deadline);
}

bool WordEditor::ensure_clipboard(std::uint64_t generation) {
  if (!clipboard_ || !clipboard_->is_open())
    watch_ready_ = false;
  if (!clipboard_) {
    clipboard_ = std::make_unique<ClipboardManager>(session_, kClipboardBudget);
    clipboard_session_ = generation;
  }
  return clipboard_session_ == generation;
}

std::optional<std::uint64_t>
WordEditor::watch_selection() const noexcept {
  return watch_ready_ && clipboard_ ? clipboard_->primary_watch() : std::nullopt;
}

std::optional<std::uint64_t>
WordEditor::watch_selection_for_select_all() const noexcept {
  return watch_ready_ && clipboard_ ? clipboard_->primary_watch_for_select_all()
                                    : std::nullopt;
}

std::optional<SelectionIdentity>
WordEditor::confirm_selection(std::uint64_t watch) {
  return confirm_selection_for_press(watch, std::nullopt);
}

std::optional<SelectionIdentity>
WordEditor::confirm_selection_for_press(
    std::uint64_t watch,
    std::optional<std::pair<Deadline, Deadline>> select_all_window) {
  const auto lease = session_.acquire_write_lease();
  if (!lease || !clipboard_ || lease->generation() != clipboard_session_)
    return std::nullopt;
  const auto source = clipboard_->confirm_primary_selection(
      watch, Clock::now() + kClipboardBudget);
  if (!source || !lease->valid() ||
      (select_all_window && !clipboard_->primary_publication_in_window(
                                watch, select_all_window->first, select_all_window->second)))
    return std::nullopt;
  return source;
}

std::optional<SelectionIdentity>
WordEditor::selection_origin(Deadline deadline) const {
  return clipboard_ ? clipboard_->capture_primary_identity(deadline)
                    : std::nullopt;
}

std::optional<std::string>
WordEditor::editor_context(Deadline deadline, std::string_view expected_token,
                           WaitFunction wait, bool preparation) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  const auto started = Clock::now();
  const auto diagnose = [&](const char *stage, AccessibleStatus status) {
    const auto elapsed = std::chrono::duration_cast<std::chrono::microseconds>(
                             Clock::now() - started)
                             .count();
    std::fprintf(
        stderr,
        "[punto-e2e] origin_refused stage=%s status=%u elapsed_us=%lld\n",
        stage, static_cast<unsigned>(status), static_cast<long long>(elapsed));
  };
#endif
  auto lease = session_.acquire_write_lease();
  if (!lease || !lease->valid() || !lease->info().wayland_display.empty()) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    diagnose("lease", AccessibleStatus::Unavailable);
#endif
    return std::nullopt;
  }
  const auto setup_deadline =
      std::min(deadline, Clock::now() + std::chrono::milliseconds{20});
  auto connection = lease->open_bounded_connection(setup_deadline);
  if (!connection.is_open()) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    diagnose("connection", AccessibleStatus::Unavailable);
#endif
    return std::nullopt;
  }
  const auto window = focus(connection, setup_deadline);
  const auto pid = window ? application_pid(connection, *window, setup_deadline)
                          : std::nullopt;
  if (!pid) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    diagnose("application", AccessibleStatus::Unavailable);
#endif
    return std::nullopt;
  }
  // A slow accessibility provider must not hold the session's write lock.
  const auto info = lease->info();
  const auto generation = lease->generation();
  lease.reset();
  auto observed = desktop_layout_->observe_editor(
      info, *pid, deadline, wait ? wait : wait_, expected_token,
      std::nullopt, AccessibleScope::Child, preparation);
  const auto current = session_.acquire_write_lease();
  if (!current || current->generation() != generation ||
      observed.status != AccessibleStatus::Observed) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    diagnose("child", observed.status);
#endif
    return std::nullopt;
  }
  return std::move(observed.token);
}

void WordEditor::start_selection_watch() {
  const auto now = Clock::now();
  if (now < next_watch_attempt_ || !session_.is_valid() ||
      session_.is_wayland_session())
    return;
  next_watch_attempt_ = now + std::chrono::milliseconds{100};
  try {
    preparing_watch_ = std::async(
        std::launch::async, [session = &session_, now]() -> PreparedWatch {
          auto observer =
              std::make_unique<ClipboardManager>(*session, kClipboardBudget);
          const auto generation =
              observer->prepare_primary_observer(now + kClipboardBudget);
          return {generation, std::move(observer)};
        });
  } catch (const std::system_error &) {
    // Leave selection shortcuts unarmed until the next idle attempt.
  }
}

void WordEditor::pump(bool input_idle) {
  if (input_idle && preparing_watch_.valid() &&
      preparing_watch_.wait_for(std::chrono::milliseconds{0}) ==
          std::future_status::ready) {
    auto [generation, observer] = preparing_watch_.get();
    // A regular edit may have opened its own connection in the meantime.
    if (!pending_ && (!clipboard_ || !clipboard_->is_open()) &&
        observer->is_open()) {
      const auto lease = session_.acquire_write_lease();
      if (lease && lease->generation() == generation) {
        clipboard_ = std::move(observer);
        clipboard_session_ = generation;
        watch_ready_ = false;
        return;
      }
    }
  }
  if (!pending_ && (!clipboard_ || !clipboard_->is_open())) {
    watch_ready_ = false;
    if (input_idle && !preparing_watch_.valid())
      start_selection_watch();
    return;
  }
  if (!clipboard_)
    return;
  const auto lease = session_.acquire_write_lease();
  if (!lease || lease->generation() != clipboard_session_) {
    std::fprintf(
        stderr,
        "[punto] clipboard session retired lease_present=%d "
        "lease_generation=%llu clipboard_session=%llu\n",
        static_cast<int>(lease.has_value()),
        static_cast<unsigned long long>(lease ? lease->generation() : 0),
        static_cast<unsigned long long>(clipboard_session_));
    if (pending_)
      retired_clipboard_data_ = pending_->previous.payload;
    clipboard_.reset();
    pending_.reset();
    retained_word_selection_.reset();
    revoked_word_context_.reset();
    clipboard_session_ = 0;
    return;
  }
  (void)clipboard_->pump_events();
  // A press can arrive between an idle poll and adoption. Require a new
  // empty input poll after adoption, with no partial frame, before arming.
  if (input_idle && clipboard_->is_open())
    watch_ready_ = true;
  if (!pending_) {
    return;
  }
  const auto receipt = pending_->receipt;
  const auto retire_pending = [&] {
    retired_clipboard_data_ = pending_->previous.payload;
    if (receipt) {
      clipboard_->cancel_paste_receipt(*receipt);
    }
    clipboard_->cancel_publication_witness(pending_->publication);
    pending_.reset();
  };
  constexpr auto kRestoreAttemptBudget = std::chrono::milliseconds{20};
  const auto restore_pending = [&] {
    const auto attempt_now = Clock::now();
    if (pending_->restore_only_at && attempt_now < *pending_->restore_only_at)
      return;
    const auto budget = attempt_now + kRestoreAttemptBudget;
    const auto work_deadline = attempt_now >= pending_->retirement_deadline
                                   ? budget
                                   : std::min(pending_->retirement_deadline, budget);
    const auto status = clipboard_->restore_payload_if_generation(
        Selection::Clipboard, pending_->generation, pending_->previous,
        work_deadline);
    if (status == PayloadRestoreStatus::Restored) {
      if (receipt) {
        clipboard_->cancel_paste_receipt(*receipt);
      }
      pending_.reset();
      return;
    }
    const auto now = Clock::now();
    if (status == PayloadRestoreStatus::Terminal) {
      retire_pending();
      return;
    }
    if (status == PayloadRestoreStatus::Retryable &&
        clipboard_->is_open() &&
        clipboard_->locally_owns_generation(Selection::Clipboard,
                                            pending_->generation)) {
      // Hand recovery to the service loop. The receipt still fences late
      // requests from the original client until this generation is gone.
      pending_->restore_only_at = pending_->restore_only_at
                                      ? now + kPendingPasteReceiptQuietBudget
                                      : now;
    } else if (status == PayloadRestoreStatus::AwaitingProof) {
      pending_->uncertain_restore = true;
      pending_->restore_only_at = now;
    } else {
      retire_pending();
    }
  };
  // Observe owner changes even during input. A witness only resolves a
  // submitted write. A confirmed publisher must retain its live generation.
  if (!pending_->uncertain_restore &&
      (!clipboard_->is_open() ||
       !clipboard_->locally_owns_generation(Selection::Clipboard,
                                             pending_->generation))) {
    retire_pending();
    return;
  }
  if ((pending_->restore_only_at || pending_->uncertain_restore) && !input_idle)
    return;
  if (pending_->uncertain_restore) {
    if (!pending_->restore_admitted) {
      return;
    }
    // ClipboardManager bounds each submitted write by its own witness.
    // The earlier paste deadline never authorizes or retires that write.
    const auto status = clipboard_->check_submitted_publication(
        Selection::Clipboard, pending_->publication,
        Clock::now() + kRestoreAttemptBudget);
    if (status == PayloadRestoreStatus::Terminal)
      retire_pending();
    return;
  }
  if (receipt && !pending_->restore_only_at) {
    const auto receipt_status = clipboard_->paste_receipt_status(*receipt);
    if (receipt_status == PasteReceiptStatus::Pending) {
      if (pending_->restore_admitted &&
          Clock::now() >= pending_->retirement_deadline) {
        retire_pending();
      }
      return;
    }
    if (receipt_status == PasteReceiptStatus::Delivered) {
      const auto request_sequence =
          clipboard_->paste_receipt_request_seq(*receipt);
      const auto now = Clock::now();
      const auto restore_ceiling = pending_->retirement_deadline;
      const Deadline restore_deadline =
          pending_->receipt_restore_deadline.value_or(
              std::min(now + kPendingPasteReceiptMaxBudget, restore_ceiling));
      const bool absolute_deadline_reached = now >= restore_deadline;
      if (!absolute_deadline_reached &&
          (!pending_->receipt_quiet_deadline ||
           request_sequence != pending_->request_sequence)) {
        if (!pending_->receipt_restore_deadline) {
          pending_->receipt_restore_deadline = restore_deadline;
        }
        pending_->request_sequence = request_sequence;
        pending_->receipt_quiet_deadline =
            std::min(now + kPendingPasteReceiptQuietBudget, restore_deadline);
        return;
      }
      if (!absolute_deadline_reached &&
          now < pending_->receipt_quiet_deadline.value_or(now)) {
        return;
      }
    }
  }
  if (!pending_->restore_admitted) {
    return;
  }
  restore_pending();
}

void WordEditor::reset() {
  // A status/config reset cannot revoke a payload already requested by an app.
  // Session loss and foreign ownership are handled by the same pump authority.
  pump();
  // Cleanup identity, including failed lineage, is not an analysis intent.
  // Execute alone admits or invalidates it and always proves a new range.
  desktop_layout_->reset();
}

WordEditOutcome WordEditor::execute(const WordEditRequest &request) {
  active_editor_token_.clear();
  ScopeExit clear_active_editor_token{[&] { active_editor_token_.clear(); }};
  WordEditOutcome outcome;
  bool current_word =
      request.operation == WordEditOperation::CurrentWordLayout ||
      request.operation == WordEditOperation::CurrentWordCase;
  const bool inverse = request.operation == WordEditOperation::Inverse;
  const bool counted = request.operation == WordEditOperation::Word || inverse;
  const bool word = counted || current_word;
  const bool require_boundary = word && !inverse;
  const auto contains_literal_tab = [](std::string_view orig,
                                       std::string_view repl) {
    return orig.find('\t') != std::string_view::npos ||
           repl.find('\t') != std::string_view::npos;
  };
  bool paste_word = word && contains_literal_tab(request.expected,
                                                 request.replacement);
  const bool native_undo = request.operation == WordEditOperation::NativeUndo;
  const bool selection =
      request.operation == WordEditOperation::SelectionLayout ||
      request.operation == WordEditOperation::SelectionCase ||
      request.operation == WordEditOperation::SelectionTranslit;
  const auto valid_expected_position =
      [](const std::optional<WordEditPosition> &position) {
        return position && !position->object.empty() &&
               position->object != "/" && position->caret >= 0 &&
               position->caret <= std::numeric_limits<std::int32_t>::max();
      };
  const bool valid_unrepaired_trimmed_inverse =
      inverse && request.trimmed_space_unrepaired &&
      !request.repaired_trimmed_space && !request.single_paste_selection &&
      !request.held_tab_deadline && !paste_word &&
      valid_expected_position(request.expected_position) &&
      !request.expected_editor_token.empty();
  if ((!word && !native_undo && !selection) ||
      (request.trimmed_space_unrepaired && !valid_unrepaired_trimmed_inverse) ||
      (native_undo && (request.expected_editor_token.empty() ||
                       !valid_expected_position(request.expected_position))) ||
      (request.held_tab_deadline &&
       (!word || current_word ||
        request.expected.find('\t') != std::string::npos ||
        request.replacement.find('\t') != std::string::npos)) ||
      (word && !current_word &&
       (request.expected.empty() || request.expected == request.replacement)) ||
      request.target_layout < -1 || request.target_layout > 1 ||
      request.source_layout < 0 || request.source_layout > 1 ||
      request.session_generation == 0 || request.source_locked_mods < -1 ||
      request.source_locked_mods > 255) {
    return outcome;
  }
  if (word) {
    outcome.retry_policy = WordEditRetryPolicy::AfterFreshInput;
  }
  const auto started = Clock::now();
  auto hard_deadline = started + kTotalMacroBudget;
  if (request.held_tab_deadline) {
    hard_deadline = std::min(hard_deadline, *request.held_tab_deadline);
    if (started >= hard_deadline) {
      return outcome;
    }
  }
  // A deferral may outlive the pending receipt. Never rebind to the current pane.
  if (selection &&
      (request.expected_editor_token.empty() ||
       !request.expected_selection_origin)) {
    outcome.rejection_stage = "editor_context";
    return outcome;
  }
  outcome.rejection_stage = "busy";
  // A late restore belongs to the service loop, never to a new hotkey.
  if (pending_ && pending_->restore_only_at)
    return outcome;
  pump();
  const bool held_tab_paste = request.held_tab_deadline.has_value();
  const bool needs_clipboard_payload = word || held_tab_paste || selection;
  if (needs_clipboard_payload) {
    const auto retirement_deadline =
        hard_deadline - kMacroBudget - kSelectionCleanupBudget;
    while (pending_ && !pending_->restore_only_at && pending_->receipt &&
           pending_->restore_admitted &&
           clipboard_ &&
           clipboard_->paste_receipt_status(*pending_->receipt) ==
               PasteReceiptStatus::Delivered &&
           Clock::now() < retirement_deadline) {
      const auto until = std::min(retirement_deadline,
                                  Clock::now() + std::chrono::milliseconds{1});
      if (wait_) {
        try {
          if (!wait_(until)) {
            return outcome;
          }
        } catch (...) {
          return outcome;
        }
      } else {
        std::this_thread::sleep_until(until);
      }
      pump();
    }
  }
  if (pending_ && (native_undo || needs_clipboard_payload ||
                   Clock::now() < pending_->edit_block_deadline)) {
    return outcome;
  }
  std::optional<std::uint64_t> published_paste_generation;
  // Unsent publications have a cleanup window once the macro releases them.
  // Sent pastes keep the original receipt deadlines.
  ScopeExit paste_lifetime{[&] {
    if (published_paste_generation && pending_ &&
        pending_->generation == *published_paste_generation) {
      pending_->restore_admitted = true;
      if (!pending_->receipt) {
        pending_->retirement_deadline = std::max(
            pending_->retirement_deadline,
            Clock::now() + kPendingPasteRestoreReserve);
      }
    }
  }};
  auto deadline = std::min(Clock::now() + kMacroBudget, hard_deadline);
  outcome.rejection_stage = "macro_lock";
  MacroLock lock;
  MacroLockGuard guard{lock, std::chrono::milliseconds{0}};
  if (!guard.owns_lock()) {
    return outcome;
  }
  outcome.rejection_stage = "session";
  auto lease = session_.acquire_write_lease();
  if (!lease || !lease->valid() || !lease->info().wayland_display.empty() ||
      lease->generation() != request.session_generation) {
    return outcome;
  }
  outcome.rejection_stage = "connection";
  auto connection = lease->open_bounded_connection(deadline);
  if (!connection.is_open()) {
    return outcome;
  }
  outcome.rejection_stage = "xkb";
  auto extension = reply<xcb_xkb_use_extension_reply_t>(
      connection, xcb_xkb_use_extension(connection.get(), 1, 0).sequence,
      deadline);
  if (!extension || !extension->supported) {
    return outcome;
  }
  KeyboardBinding keyboard_binding;
  if (!keyboard_binding.subscribe(connection, deadline)) {
    return outcome;
  }
  outcome.rejection_stage = "keymap";
  const auto keyboard = make_keyboard_plan(connection, deadline);
  if (!keyboard || !keyboard_binding.poll_valid(connection, deadline)) {
    return outcome;
  }
  const auto *setup = xcb_get_setup(connection.get());
  if (setup == nullptr) {
    return outcome;
  }
  const auto min_keycode = setup->min_keycode;
  const auto max_keycode = setup->max_keycode;
  outcome.rejection_stage = "context";
  const auto allowed_locks = static_cast<std::uint8_t>(
      keyboard->num_lock_mask | keyboard->caps_lock_mask);
  const auto initial_state =
      idle_layout(connection, keyboard_binding, allowed_locks, deadline);
  const auto initial_focus = focus(connection, deadline);
  if (!initial_state || !initial_focus ||
      initial_state->group != request.source_layout ||
      (request.expected_focus != 0 &&
       request.expected_focus != *initial_focus) ||
      (request.source_locked_mods >= 0 &&
       request.source_locked_mods != initial_state->locked_mods)) {
    if (inverse && !request.protected_space_inverse() &&
        valid_expected_position(request.expected_position) &&
        !request.expected_editor_token.empty() && initial_state &&
        initial_focus && initial_state->group != request.source_layout &&
        (request.expected_focus == 0 ||
         request.expected_focus == *initial_focus) &&
        (request.source_locked_mods < 0 ||
         request.source_locked_mods == initial_state->locked_mods)) {
      outcome.allow_native_undo_fallback = true;
    }
    return outcome;
  }
  if (!keyboard_binding.subscribe_focus(connection, *initial_focus, deadline)) {
    return outcome;
  }
  // A selected range (including its exact inverse) is not a typed word.
  const bool selected_span =
      selection || (inverse && (request.single_paste_selection ||
                                request.protected_space_inverse()));
  const auto max_paste_chars = selected_span ? kAccessibleRangeCharacters
                                             : kMaxCharacters;
  const auto valid_paste_only_text = [&](std::string_view text) {
    if (text.empty() || text.size() > kAccessibleRangeBytes ||
        !g_utf8_validate(text.data(), static_cast<gssize>(text.size()),
                         nullptr)) {
      return false;
    }
    const auto chars = utf8_codepoint_count(text);
    return chars > 0 && chars <= max_paste_chars;
  };
  const auto safe_codepoint_cursor_steps = [](std::string_view text,
                                               bool plain_tabs = false) {
    if (text.empty() ||
        !g_utf8_validate(text.data(), static_cast<gssize>(text.size()),
                         nullptr)) {
      return false;
    }
    const char *cursor = text.data();
    const char *end = text.data() + text.size();
    while (cursor < end) {
      const gunichar ch = g_utf8_get_char(cursor);
      const auto type = g_unichar_type(ch);
      if (g_unichar_ismark(ch) || type == G_UNICODE_FORMAT ||
          (g_unichar_iscntrl(ch) && !(plain_tabs && ch == '\t')) ||
          (ch >= 0x1100U && ch <= 0x11FFU) ||
          (ch >= 0xA960U && ch <= 0xA97FU) ||
          (ch >= 0xD7B0U && ch <= 0xD7FFU) ||
          (ch >= 0x1F1E6U && ch <= 0x1F1FFU) ||
          (ch >= 0x1F3FBU && ch <= 0x1F3FFU) ||
          (ch >= 0xE0020U && ch <= 0xE007FU)) {
        return false;
      }
      cursor = g_utf8_next_char(cursor);
    }
    return true;
  };
  const auto protected_forward_inverse_eligible = [&](std::string_view orig,
                                                      std::string_view repl) {
    return valid_paste_only_text(orig) && valid_paste_only_text(repl) &&
           safe_codepoint_cursor_steps(repl);
  };
  const auto ends_with_whitespace = [](std::string_view text) {
    if (text.empty() ||
        !g_utf8_validate(text.data(), static_cast<gssize>(text.size()),
                         nullptr)) {
      return false;
    }
    const char *last =
        g_utf8_find_prev_char(text.data(), text.data() + text.size());
    return last != nullptr && g_unichar_isspace(g_utf8_get_char(last));
  };
  const auto single_trailing_space_pair =
      [&](std::string_view orig, std::string_view repl,
          bool allow_unrepaired_short_orig = false) {
        if (!g_utf8_validate(orig.data(), static_cast<gssize>(orig.size()),
                             nullptr) ||
            !g_utf8_validate(repl.data(), static_cast<gssize>(repl.size()),
                             nullptr)) {
          return false;
        }
        const bool short_orig = allow_unrepaired_short_orig && !orig.empty() &&
                                !ends_with_whitespace(orig);
        if ((!short_orig && (orig.size() < 2 || !orig.ends_with(' '))) ||
            repl.size() < 2 || !repl.ends_with(' ')) {
          return false;
        }
        const std::string_view orig_body =
            short_orig ? orig : std::string_view{orig.data(), orig.size() - 1};
        const std::string_view repl_body{repl.data(), repl.size() - 1};
        return !orig_body.empty() && !repl_body.empty() &&
               orig_body != repl_body && repl_body != orig &&
               !ends_with_whitespace(orig_body) &&
               !ends_with_whitespace(repl_body);
      };
  // A tab anywhere in a blank-terminated paste requires PlainSelection.
  // Rich single-space repair cannot account for a normalized internal tab.
  const auto has_unsupported_trailing_whitespace =
      [&](std::string_view orig, std::string_view repl,
          bool allow_unrepaired_short_orig = false) {
        if (!ends_with_whitespace(orig) && !ends_with_whitespace(repl)) {
          return false;
        }
        if (contains_literal_tab(orig, repl) ||
            (selection && !protected_forward_inverse_eligible(orig, repl)) ||
            !single_trailing_space_pair(orig, repl,
                                        allow_unrepaired_short_orig)) {
          return true;
        }
        const bool short_orig = allow_unrepaired_short_orig && !orig.empty() &&
                                !ends_with_whitespace(orig);
        const std::string_view orig_body =
            short_orig ? orig : std::string_view{orig.data(), orig.size() - 1};
        const std::string_view repl_body{repl.data(), repl.size() - 1};
        if (orig_body.size() >
                static_cast<std::size_t>(kAccessibleRangeBytes) ||
            repl_body.size() >
                static_cast<std::size_t>(kAccessibleRangeBytes)) {
          return true;
        }
        const auto body_chars = g_utf8_strlen(
            repl_body.data(), static_cast<gssize>(repl_body.size()));
        const auto orig_chars = g_utf8_strlen(
            orig_body.data(), static_cast<gssize>(orig_body.size()));
        const auto limit = selected_span ? kAccessibleRangeCharacters
                                         : kAccessibleWordSelectionCharacters;
        return body_chars <= 0 || body_chars > limit || orig_chars <= 0 ||
               orig_chars > limit;
      };
  const auto is_plain_space_stroke = [](const Stroke &stroke,
                                        int target_group) {
    return stroke.text == " " && stroke.key == kSpace && !stroke.shifted &&
           stroke.group == target_group;
  };
  const auto prepare_space_stroke =
      [&](int target_group) -> std::optional<Stroke> {
    auto space_plan = plan_text(" ", keyboard->alphabet,
                                static_cast<std::uint8_t>(target_group));
    if (!space_plan || space_plan->size() != 1 ||
        !is_plain_space_stroke(space_plan->front(), target_group)) {
      return std::nullopt;
    }
    return space_plan->front();
  };
  const auto can_fallback_unrepresentable_native_undo = [&] {
    return inverse && !request.protected_space_inverse() &&
           valid_expected_position(request.expected_position) &&
           !request.expected_editor_token.empty() &&
           (request.single_paste_selection ||
            (!ends_with_whitespace(request.expected) &&
             !ends_with_whitespace(request.replacement)));
  };
  // A literal separator is one cursor step in a plain field. Its presence
  // never authorizes a paste: the selected range must prove that field type.
  const auto plain_suffix_inverse = [&] {
    if (!inverse || request.protected_space_inverse())
      return false;
    const auto body = request.expected.find_last_not_of(" \t") + 1;
    const auto original_body = request.replacement.find_last_not_of(" \t") + 1;
    const auto suffix = std::string_view{request.expected}.substr(body);
    return !suffix.empty() && (suffix != " " || paste_word) &&
           original_body != 0 &&
           suffix == std::string_view{request.replacement}.substr(original_body) &&
           safe_codepoint_cursor_steps(
               std::string_view{request.expected}.substr(0, body), true);
  }();
  outcome.rejection_stage = "text_plan";
  auto expected =
      word && !current_word
          ? plan_text(request.expected, keyboard->alphabet,
                      static_cast<std::uint8_t>(request.source_layout))
          : std::optional<std::vector<Stroke>>{std::vector<Stroke>{}};
  const auto replacement_group = static_cast<std::uint8_t>(
      request.target_layout < 0 ? request.source_layout
                                : request.target_layout);
  auto replacement =
      word && !current_word && !request.replacement.empty()
          ? plan_text(request.replacement, keyboard->alphabet,
                      replacement_group)
          : std::optional<std::vector<Stroke>>{std::vector<Stroke>{}};
  bool paste_only_inverse = false;
  std::optional<Stroke> validated_paste_space;
  std::optional<std::array<PrintableKeys, 2>> printable_keys_by_group;
  if (expected && replacement) {
    std::array<PrintableKeys, 2> resolved_printable{};
    if (!resolve_locked_levels(
            connection, initial_state->locked_mods, keyboard->num_lock_mask,
            keyboard->xkb_map_identity, *expected, *replacement, deadline,
            false, Translation::None, {}, false, &resolved_printable,
            &keyboard->modifier_masks)) {
      if (inverse && !request.protected_space_inverse() &&
          valid_expected_position(request.expected_position) &&
          !request.expected_editor_token.empty()) {
        outcome.allow_native_undo_fallback = true;
      }
      return outcome;
    }
    printable_keys_by_group = resolved_printable;
  } else if (inverse && !held_tab_paste &&
             valid_expected_position(request.expected_position) &&
             !request.expected_editor_token.empty() &&
             valid_paste_only_text(request.expected) &&
             valid_paste_only_text(request.replacement) &&
             (plain_suffix_inverse ||
              (!paste_word && safe_codepoint_cursor_steps(request.expected) &&
               !has_unsupported_trailing_whitespace(
                   request.expected, request.replacement,
                   valid_unrepaired_trimmed_inverse))) &&
             request.expected != request.replacement) {
    std::vector<Stroke> no_expected;
    std::vector<Stroke> space_replacement;
    const bool wants_space =
        !plain_suffix_inverse && request.replacement.ends_with(' ');
    if (wants_space) {
      if (const auto space_stroke = prepare_space_stroke(replacement_group)) {
        space_replacement.push_back(*space_stroke);
      }
    }
    std::array<PrintableKeys, 2> resolved_printable{};
    if (!resolve_locked_levels(
            connection, initial_state->locked_mods, keyboard->num_lock_mask,
            keyboard->xkb_map_identity, no_expected, space_replacement,
            deadline, false, Translation::None, {}, false, &resolved_printable,
            &keyboard->modifier_masks)) {
      if (can_fallback_unrepresentable_native_undo()) {
        outcome.allow_native_undo_fallback = true;
      }
      return outcome;
    }
    printable_keys_by_group = resolved_printable;
    if (wants_space && space_replacement.size() == 1 &&
        is_plain_space_stroke(space_replacement.front(), replacement_group)) {
      validated_paste_space = space_replacement.front();
    }
    expected.reset();
    replacement.reset();
    paste_only_inverse = true;
  } else {
    if (can_fallback_unrepresentable_native_undo()) {
      outcome.allow_native_undo_fallback = true;
    }
    return outcome;
  }
  if (word && !current_word && !paste_only_inverse)
    outcome.replacement_keys = replacement_physical_keys(
        connection, *keyboard, request.expected, request.replacement,
        request.source_layout, replacement_group, initial_state->locked_mods,
        deadline, request.source_keys);

  const auto clipboard_time = [&] {
    return Clock::now() + kClipboardBudget < deadline;
  };
  outcome.rejection_stage = "clipboard_budget_before_open";
  if (!clipboard_time()) {
    return outcome;
  }
  outcome.rejection_stage = "clipboard_open";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  // The background observer can already have interned the clipboard atoms.
  punto_e2e_before_clipboard_open();
#endif
  if (!ensure_clipboard(lease->generation()) || !clipboard_->open(deadline)) {
    return outcome;
  }
  outcome.rejection_stage = "clipboard_budget_after_open";
  if (!clipboard_time()) {
    return outcome;
  }
  outcome.rejection_stage = "active_window";
  GuiRenderer renderer = GuiRenderer::Other;
  const auto kind = clipboard_->active_window_kind(renderer);
  if (kind == ActiveWindowKind::Unknown ||
      (paste_only_inverse && kind != ActiveWindowKind::Gui) ||
      (word && !current_word && !paste_only_inverse && replacement->empty())) {
    return outcome;
  }
  const bool chromium_editor =
      kind == ActiveWindowKind::Gui && renderer == GuiRenderer::ChromiumBrowser;
  const bool case_paste_inverse = [&] {
    if (!inverse || !chromium_editor || !request.layout_word_pasted ||
        request.source_layout != request.target_layout ||
        utf8_codepoint_count(request.replacement) <=
            static_cast<std::size_t>(kBrowserReplayStrokeLimit)) {
      return false;
    }
    auto cased = invert_case(request.replacement);
    if (request.trimmed_space_unrepaired && cased.ends_with(' '))
      cased.pop_back();
    return cased == request.expected;
  }();
  std::optional<AccessibleObservation> terminal_origin;
  std::string terminal_replacement;
  int terminal_target = request.target_layout;
  if (kind == ActiveWindowKind::Terminal && !selection) {
    outcome.rejection_stage = "terminal_history_unavailable";
    // Ctrl+Z stops a terminal child; only our counted inverse is permitted.
    if (native_undo || !request.allow_terminal || request.expected.empty() ||
        request.expected_editor_token.empty() ||
        request.expected.find('\t') != std::string::npos ||
        !terminal_text(request.expected)) {
      return outcome;
    }
    if (current_word) {
      if (request.operation == WordEditOperation::CurrentWordCase) {
        terminal_replacement = invert_case(request.expected);
        outcome.replacement_keys = replacement_physical_keys(
            connection, *keyboard, request.expected, terminal_replacement,
            request.source_layout, request.source_layout,
            initial_state->locked_mods, deadline, request.source_keys);
      } else {
        const int source =
            source_group(request.expected, request.source_layout, *keyboard);
        const auto converted = transform_layout(
            connection, *keyboard, request.expected, source,
            initial_state->locked_mods, deadline,
            source == request.source_layout ? std::span{request.source_keys}
                                            : std::span<const KeyEntry>{},
            true, &outcome.replacement_keys);
        if (!converted)
          return outcome;
        terminal_replacement = *converted;
        terminal_target = 1 - source;
      }
      expected = plan_text(request.expected, keyboard->alphabet,
                           static_cast<std::uint8_t>(request.source_layout));
      replacement = plan_text(terminal_replacement, keyboard->alphabet,
                              static_cast<std::uint8_t>(terminal_target));
      if (!expected || !replacement || replacement->empty() ||
          terminal_replacement == request.expected ||
          !terminal_text(terminal_replacement) ||
          !resolve_locked_levels(
              connection, initial_state->locked_mods, keyboard->num_lock_mask,
              keyboard->xkb_map_identity, *expected, *replacement, deadline)) {
        return outcome;
      }
      current_word = false;
    } else {
      terminal_replacement = request.replacement;
      if (!terminal_replacement.empty() && !terminal_text(terminal_replacement))
        return outcome;
    }
    outcome.terminal_history = true;
  } else if (kind == ActiveWindowKind::Terminal && selection) {
    outcome.rejection_stage = "editor_context";
    const auto pid = application_pid(connection, *initial_focus, deadline);
    if (!pid) {
      outcome.rejection_stage = "editor_process_unavailable";
      return outcome;
    }
    if (!lease->valid()) {
      return outcome;
    }
    const std::string_view expected_terminal_token{
        request.expected_editor_token};
    auto observed = desktop_layout_->observe_editor(
        lease->info(), *pid, deadline, wait_, expected_terminal_token,
        std::nullopt, AccessibleScope::Child);
    if (observed.status != AccessibleStatus::Observed ||
        !observed.terminal_child || !lease->valid() ||
        observed.provider_pid != *pid || observed.token.empty() ||
        (!expected_terminal_token.empty() &&
         observed.token != expected_terminal_token)) {
      return outcome;
    }
    terminal_origin = std::move(observed);
    outcome.editor_token = terminal_origin->token;
    if (active_editor_token_.empty()) {
      active_editor_token_ = terminal_origin->token;
    }
  }
  const bool observe_gui_word_transition =
      word && kind == ActiveWindowKind::Gui &&
      (request.operation == WordEditOperation::CurrentWordLayout ||
       (request.target_layout >= 0 &&
        request.target_layout != request.source_layout));
  std::optional<AccessibleObservation> initial_editor;
  std::optional<std::uint32_t> editor_pid;
  const auto position_matches = [&](const AccessibleObservation &observed) {
    if (!request.expected_position)
      return !(inverse || native_undo) || kind != ActiveWindowKind::Gui;
    return valid_expected_position(request.expected_position) &&
           request.expected_position->object == observed.object &&
           observed.caret >= 0 &&
           request.expected_position->caret == observed.caret &&
           observed.selection_start == observed.caret &&
           observed.selection_end == observed.caret;
  };
  // Pin the endpoint of the verified replacement, never the caret seen
  // after an input handler has had a chance to redirect it.
  const auto remember_position = [&](const AccessibleObservation &source) {
    const auto end = std::max(source.caret, source.selection_end);
    const auto start =
        end - static_cast<std::int64_t>(utf8_codepoint_count(outcome.original));
    if (start >= 0 && !source.object.empty() && source.object != "/") {
      outcome.replacement_position = WordEditPosition{
          source.object,
          start + static_cast<std::int64_t>(
                      utf8_codepoint_count(outcome.replacement))};
    }
  };
  const bool tracked_manual = current_word && !request.expected.empty() &&
                              !request.expected_editor_token.empty();
  const auto observe_gui = [&](
      Deadline until, const std::optional<AccessibleRange> &range = std::nullopt,
      AccessibleScope scope = AccessibleScope::Range) {
    const auto &token =
        initial_editor ? initial_editor->token : request.expected_editor_token;
    auto observed = desktop_layout_->observe_editor(
        lease->info(), *editor_pid, until, wait_, token, range, scope);
    // A change discovered at any verification retires the same typing
    // history. A temporary outage gives us no evidence of a different field.
    if (tracked_manual &&
        (observed.status == AccessibleStatus::Stale ||
         (observed.status == AccessibleStatus::Observed &&
          observed.token != token)))
      outcome.stale_word_origin = true;
    return observed;
  };
  const bool renderer_layout =
      renderer != GuiRenderer::Other && !held_tab_paste &&
      (request.operation == WordEditOperation::CurrentWordLayout ||
       request.operation == WordEditOperation::Word ||
       (inverse && !request.single_paste_selection &&
        !request.protected_space_inverse() &&
        (request.layout_word_pasted ||
         request.source_layout != request.target_layout)));
  const bool track_typing_position =
      kind == ActiveWindowKind::Gui &&
      (request.operation == WordEditOperation::Word || tracked_manual);
  const auto tracked_span_count = [&]() -> std::int64_t {
    if (!track_typing_position)
      return 0;
    const std::size_t count = current_word
                                  ? utf8_codepoint_count(request.expected)
                                  : expected->size();
    if (count == 0 ||
        count > static_cast<std::size_t>(
                    std::numeric_limits<std::int32_t>::max()))
      return -1;
    return static_cast<std::int64_t>(count);
  }();
  const auto collapsed_editor_range = [](const AccessibleObservation &observed) {
    return observed.caret >= 0 && observed.selection_start == observed.caret &&
           observed.selection_end == observed.caret &&
           observed.range.start == observed.caret &&
           observed.range.end == observed.caret;
  };
  const auto collapsed_typing_observation =
      [&](const AccessibleObservation &observed) {
        return collapsed_editor_range(observed) &&
               observed.character_count >= 0 &&
               observed.caret <= observed.character_count &&
               observed.initial_caret >= 0 &&
               observed.initial_character_count >= 0 &&
               observed.initial_caret <= observed.initial_character_count;
      };
  const bool allow_trailing_space_gap =
      request.operation == WordEditOperation::Word && expected &&
      expected->size() > 1 && request.expected.ends_with(' ') &&
      request.source_keys.size() == expected->size() &&
      request.source_keys.back().code == KEY_SPACE;
  const auto reject_stale_inverse = [&] {
    outcome.rejection_stage = "inverse_editor_changed";
    outcome.retry_policy = WordEditRetryPolicy::Never;
    outcome.allow_native_undo_fallback = false;
    return outcome;
  };
  if (kind == ActiveWindowKind::Gui) {
    outcome.rejection_stage = "editor_context";
    if ((counted || native_undo) && request.expected_editor_token.empty()) {
      outcome.rejection_stage = "editor_origin_missing";
      outcome.retry_policy = WordEditRetryPolicy::Never;
      return outcome;
    }
    if ((inverse || native_undo) &&
        !valid_expected_position(request.expected_position)) {
      outcome.rejection_stage = "inverse_position_missing";
      outcome.retry_policy = WordEditRetryPolicy::Never;
      return outcome;
    }
    editor_pid = application_pid(connection, *initial_focus, deadline);
    if (!editor_pid) {
      outcome.rejection_stage = "editor_process_unavailable";
      return outcome;
    }
    const std::string_view expected_gui_token{request.expected_editor_token};
    auto observed = observe_gui(
        deadline, std::nullopt,
        selection                                     ? AccessibleScope::Selection
        : (track_typing_position || paste_only_inverse ||
           valid_unrepaired_trimmed_inverse)
            ? AccessibleScope::TypingPosition
            : AccessibleScope::Range);
    if (observed.status != AccessibleStatus::Observed || !lease->valid() ||
        (!expected_gui_token.empty() && observed.token != expected_gui_token)) {
      const auto now = Clock::now();
      std::fprintf(
          stderr,
          "[punto] Editor admission refused scope=1 status=%u operation=%u "
          "expected_token_present=%d lease_valid=%d elapsed_us=%lld "
          "remaining_us=%lld\n",
          static_cast<unsigned>(observed.status),
          static_cast<unsigned>(request.operation),
          !request.expected_editor_token.empty(), lease->valid(),
          static_cast<long long>(
              std::chrono::duration_cast<std::chrono::microseconds>(now -
                                                                    started)
                  .count()),
          static_cast<long long>(
              std::chrono::duration_cast<std::chrono::microseconds>(deadline -
                                                                    now)
                  .count()));
      if (observed.status == AccessibleStatus::Stale ||
          observed.status == AccessibleStatus::Unknown || !lease->valid()) {
        outcome.retry_policy = WordEditRetryPolicy::Never;
        if (inverse) {
          return reject_stale_inverse();
        }
      }
      return outcome;
    }
    if (!position_matches(observed)) {
      return reject_stale_inverse();
    }
    if ((paste_only_inverse || valid_unrepaired_trimmed_inverse) &&
        (observed.character_count < 0 ||
         observed.caret > observed.character_count ||
         observed.initial_caret != observed.caret ||
         observed.initial_character_count != observed.character_count ||
         observed.typing_gap_opened)) {
      return reject_stale_inverse();
    }
    if (track_typing_position &&
        (observed.initial_caret != observed.caret ||
         observed.initial_character_count != observed.character_count ||
         observed.typing_gap_opened)) {
      TypingTrajectory first_trajectory;
      const std::int64_t first_caret_delta =
          static_cast<std::int64_t>(observed.caret) - observed.initial_caret;
      if (tracked_span_count <= 0 || !collapsed_typing_observation(observed) ||
          !first_trajectory.apply_summary(
              observed.initial_caret, observed.initial_character_count,
              observed.caret, observed.character_count,
              observed.typing_gap_opened, allow_trailing_space_gap) ||
          first_caret_delta < 0 || first_caret_delta > tracked_span_count) {
        outcome.rejection_stage = current_word ? "current_word_caret_not_ready"
                                               : "auto_caret_not_ready";
        outcome.retry_policy = WordEditRetryPolicy::Never;
        return outcome;
      }
    }
    outcome.editor_token = observed.token;
    initial_editor = std::move(observed);
    if (selection &&
        (initial_editor->range.start < 0 ||
         initial_editor->range.end <= initial_editor->range.start)) {
      outcome.rejection_stage = "selection_range_empty";
      return outcome;
    }
    if (active_editor_token_.empty() && !initial_editor->token.empty()) {
      active_editor_token_ = initial_editor->token;
    }
  }
  const auto confirmed_paragraph_extent = [&] {
    return initial_editor && initial_editor->character_count >= 0 &&
           std::max(initial_editor->caret, initial_editor->selection_end) <=
               initial_editor->character_count;
  };
  const auto editor_child =
      initial_editor
          ? std::pair{initial_editor->provider, initial_editor->object}
          : std::pair<std::string, std::string>{};
  const auto revoke_word_context = [&] {
    if (word && initial_editor) {
      revoked_word_context_ = std::make_unique<RevokedWordContext>(
          RevokedWordContext{*initial_focus, lease->generation(),
                             request.text_input_sequence, editor_child});
    }
  };
  if (current_word && revoked_word_context_ &&
      revoked_word_context_->focus_window == *initial_focus &&
      revoked_word_context_->session_generation == lease->generation() &&
      revoked_word_context_->editor_child == editor_child &&
      request.text_input_sequence <=
          revoked_word_context_->text_input_sequence) {
    outcome.rejection_stage = "retained_selection_untrusted";
    return outcome;
  }
  bool paragraph_word = false;
  const auto editor_matches = [&](const std::optional<AccessibleRange> &range =
                                      std::nullopt,
                                  std::uint64_t *observed_us = nullptr) {
    if (observed_us != nullptr)
      *observed_us = 0;
    if (!initial_editor)
      return kind == ActiveWindowKind::Terminal;
    const bool check_object = range || native_undo;
    const auto observed = observe_gui(
        deadline, range,
        check_object
            ? (selection ? AccessibleScope::Selection : AccessibleScope::Range)
            : AccessibleScope::Child);
    // A paragraph shares its parent's focus token. Replace its verified
    // range in one paste so a page moving the caret on the first input
    // event cannot redirect subsequent keystrokes.
    if (word && !range && observed.status == AccessibleStatus::Observed &&
        observed.object != initial_editor->object)
      paragraph_word = true;
    const bool matched =
        observed.status == AccessibleStatus::Observed && lease->valid() &&
        (!native_undo ||
         (position_matches(observed) &&
          observed.caret == initial_editor->caret &&
          observed.selection_start == initial_editor->selection_start &&
          observed.selection_end == initial_editor->selection_end)) &&
        (!check_object || observed.object == initial_editor->object) &&
        (!selection || !range ||
         (observed.selection_object == initial_editor->selection_object &&
          observed.selection_start_offset ==
              initial_editor->selection_start_offset &&
          observed.range.identity == range->identity));
    if (matched && observed_us != nullptr)
      *observed_us = observed.observed_us;
    return matched;
  };
  const auto prepare_xinput = [&] {
    outcome.rejection_stage = "xinput";
    if (!connection.is_open()) {
      return false;
    }
    xcb_prefetch_extension_data(connection.get(), &xcb_input_id);
    auto xinput_barrier = reply<xcb_get_input_focus_reply_t>(
        connection, xcb_get_input_focus(connection.get()).sequence, deadline);
    if (!xinput_barrier || !connection.is_open()) {
      return false;
    }
    const auto *xinput =
        xcb_get_extension_data(connection.get(), &xcb_input_id);
    if (xinput == nullptr || xinput->present == 0 || xinput->major_opcode == 0) {
      return false;
    }
    auto xinput_version = reply<xcb_input_xi_query_version_reply_t>(
        connection, xcb_input_xi_query_version(connection.get(), 2, 0).sequence,
        deadline);
    if (!xinput_version || xinput_version->major_version < 2 ||
        !connection.is_open()) {
      return false;
    }
    struct RawInputMask {
      xcb_input_event_mask_t header;
      std::uint32_t bits;
    } raw_input_mask{{XCB_INPUT_DEVICE_ALL_MASTER, 1},
                   XCB_INPUT_XI_EVENT_MASK_RAW_KEY_PRESS |
                       XCB_INPUT_XI_EVENT_MASK_RAW_KEY_RELEASE |
                       XCB_INPUT_XI_EVENT_MASK_RAW_BUTTON_PRESS |
                       XCB_INPUT_XI_EVENT_MASK_RAW_BUTTON_RELEASE};
    const auto *current_setup = xcb_get_setup(connection.get());
    if (current_setup == nullptr) {
      return false;
    }
    const auto screen = xcb_setup_roots_iterator(current_setup);
    if (screen.rem == 0) {
      return false;
    }
    const auto selection = xcb_input_xi_select_events_checked(
        connection.get(), screen.data->root, 1, &raw_input_mask.header);
    if (!checked(connection, selection, deadline)) {
      return false;
    }
    keyboard_binding.bind_xinput(xinput->major_opcode, selection.sequence);
    return true;
  };
  const auto prepare_xtest = [&] {
    // Generated extension requests otherwise perform a blocking first lookup.
    outcome.rejection_stage = "xtest";
    xcb_prefetch_extension_data(connection.get(), &xcb_test_id);
    auto extension_barrier = reply<xcb_get_input_focus_reply_t>(
        connection, xcb_get_input_focus(connection.get()).sequence, deadline);
    if (!extension_barrier || !connection.is_open()) {
      return false;
    }
    const auto *xtest = xcb_get_extension_data(connection.get(), &xcb_test_id);
    return xtest != nullptr && xtest->present != 0;
  };
  // Same-layout GUI words finish position readiness on both sides of XI2 setup.
  const bool late_xinput = word && kind == ActiveWindowKind::Gui &&
                           !observe_gui_word_transition;
  if (!prepare_xtest() || (!late_xinput && !prepare_xinput())) {
    if (inverse && !request.protected_space_inverse() &&
        outcome.rejection_stage == "xinput" && lease->valid() &&
        (!paste_only_inverse
             ? (valid_expected_position(request.expected_position) &&
                !request.expected_editor_token.empty())
             : can_fallback_unrepresentable_native_undo())) {
      outcome.allow_native_undo_fallback = true;
    }
    return outcome;
  }
  outcome.rejection_stage = "active_client";
  const auto active_client = clipboard_->active_client_id();
  const auto resource_mask = xcb_get_setup(connection.get())->resource_id_mask;
  const auto client_of = [&](xcb_window_t window) {
    return window & ~resource_mask;
  };
  auto owner = reply<xcb_get_selection_owner_reply_t>(
      connection,
      xcb_get_selection_owner(connection.get(), XCB_ATOM_PRIMARY).sequence,
      deadline);
  if (!active_client || !owner || client_of(*initial_focus) != *active_client) {
    return outcome;
  }
  bool previous_context_admitted = false;
  bool current_receipt_active = false;
  std::optional<SelectionRead> primary_selection_baseline;
  auto previous_selection = std::move(retained_word_selection_);
  if (word && owner->owner != XCB_WINDOW_NONE &&
      client_of(owner->owner) == *active_client) {
    outcome.rejection_stage = "retained_selection_context";
    // Chromium can retain PRIMARY after our temporary selection collapses.
    // A receipt authorizes reuse only in its original child. In a fresh child,
    // an independently observed empty selection permits native preparation;
    // stale PRIMARY data is only a baseline, never the requested word.
    if (kind != ActiveWindowKind::Gui || !clipboard_time()) {
      return outcome;
    }
    outcome.rejection_stage = "retained_selection_read";
    ClipboardResult read_result = ClipboardResult::ConversionFailed;
    const auto current = clipboard_->get_text_with_owner(
        Selection::Primary, deadline, &read_result);
    const bool previous_context_matches =
        previous_selection &&
        previous_selection->focus_window == *initial_focus &&
        previous_selection->session_generation == lease->generation() &&
        previous_selection->editor_token == outcome.editor_token &&
        previous_selection->editor_child == editor_child;
    const bool fresh_physical_text =
        previous_context_matches &&
        request.text_input_sequence >
            previous_selection->fresh_text_input_after;
    const bool empty_editor_selection =
        initial_editor && collapsed_editor_range(*initial_editor);
    const bool fresh_manual_origin =
        current_word && !previous_selection && empty_editor_selection;
    const bool fresh_word_origin =
        counted && previous_selection &&
        previous_selection->focus_window == *initial_focus &&
        previous_selection->session_generation == lease->generation() &&
        previous_selection->editor_child == editor_child &&
        previous_selection->editor_token != outcome.editor_token &&
        !request.expected_editor_token.empty() &&
        request.expected_editor_token == outcome.editor_token &&
        request.text_input_sequence >
            previous_selection->fresh_text_input_after;
    const auto unreadable_identity =
        (previous_context_matches || fresh_word_origin ||
         fresh_manual_origin) &&
                !current && clipboard_->is_open() &&
                read_result == ClipboardResult::NoSelection
            ? clipboard_->get_selection_identity(Selection::Primary, deadline)
            : std::nullopt;
    const bool same_owner_unreadable =
        previous_selection && unreadable_identity &&
        unreadable_identity->owner == previous_selection->selection.owner &&
        unreadable_identity->connection_generation ==
            previous_selection->selection.connection_generation;
    if (previous_context_matches &&
        previous_selection->requires_fresh_text_input &&
        request.text_input_sequence <=
            previous_selection->fresh_text_input_after &&
        clipboard_->is_open() &&
        (!current || same_selection(previous_selection->selection, *current))) {
      // A safe stale refusal consumes neither the original stamp nor identity.
      retained_word_selection_ = std::move(previous_selection);
      outcome.rejection_stage = "retained_lineage_stale_input";
      return outcome;
    }
    if (same_owner_unreadable && !fresh_physical_text && !fresh_word_origin &&
        !same_selection_identity(previous_selection->selection,
                                 *unreadable_identity)) {
      retained_word_selection_ = std::move(previous_selection);
      outcome.rejection_stage = "retained_lineage_stale_input";
      return outcome;
    }
    // Only an explicit NONE from the same healthy owner may recover unreadable
    // lineage. A timeout cannot authorize native selection. Fresh text still
    // needs an independently proven range newer than the current identity.
    const bool fresh_lineage_admitted =
        previous_context_matches && fresh_physical_text &&
        clipboard_->is_open() &&
        ((previous_selection->requires_fresh_text_input && current &&
          same_selection(previous_selection->selection, *current)) ||
         same_owner_unreadable);
    const bool previous_receipt_matches =
        previous_context_matches &&
        (fresh_lineage_admitted ||
         (!previous_selection->requires_fresh_text_input &&
          ((current &&
            same_selection(previous_selection->selection, *current)) ||
           (!current && clipboard_->selection_identity_matches(
                            Selection::Primary, previous_selection->selection,
                            deadline)))));
    const bool previous_child_matches =
        previous_selection &&
        previous_selection->focus_window == *initial_focus &&
        previous_selection->session_generation == lease->generation() &&
        previous_selection->editor_child == editor_child;
    if (current_word && previous_child_matches && !previous_receipt_matches &&
        request.text_input_sequence <=
            previous_selection->fresh_text_input_after) {
      revoke_word_context();
      outcome.rejection_stage = "retained_selection_untrusted";
      return outcome;
    }
    // New physical provenance may prepare a new range even when the client
    // still serves cached PRIMARY. These bytes supply only the current
    // baseline; neither an old receipt nor a token acquired at Pause is proof.
    const bool fresh_readable_word_origin =
        !previous_receipt_matches && word && empty_editor_selection &&
        !request.expected_editor_token.empty() &&
        request.expected_editor_token == outcome.editor_token &&
        request.text_input_sequence > 0 &&
        (!previous_selection ||
         request.text_input_sequence >
             previous_selection->fresh_text_input_after) &&
        current && read_result == ClipboardResult::Ok &&
        clipboard_->is_open() && current->owner == owner->owner &&
        clipboard_->selection_identity_matches(Selection::Primary, *current,
                                               deadline);
    // Explicit manual commands prepare a new range at the observed caret.
    // Cached PRIMARY is its baseline, never authority to replay old bytes.
    const bool fresh_readable_manual_origin =
        current_word &&
        (!previous_child_matches ||
         request.text_input_sequence >
             previous_selection->fresh_text_input_after) &&
        current && read_result == ClipboardResult::Ok &&
        clipboard_->is_open() && current->owner == owner->owner &&
        clipboard_->selection_identity_matches(Selection::Primary, *current,
                                               deadline);
    const bool fresh_origin_empty_selection =
        empty_editor_selection &&
        ((current_word && previous_selection &&
          previous_selection->focus_window == *initial_focus &&
          previous_selection->session_generation == lease->generation() &&
          previous_selection->editor_token != outcome.editor_token &&
          previous_selection->editor_child != editor_child &&
          (!previous_selection->requires_fresh_text_input ||
           request.text_input_sequence >
               previous_selection->fresh_text_input_after) &&
          current) ||
         (fresh_word_origin && same_owner_unreadable) ||
         (fresh_manual_origin && unreadable_identity &&
          unreadable_identity->owner == owner->owner) ||
         fresh_readable_word_origin || fresh_readable_manual_origin);
    if (previous_receipt_matches) {
      previous_context_admitted = true;
      primary_selection_baseline = current ? current : unreadable_identity;
      if (!primary_selection_baseline) {
        primary_selection_baseline = previous_selection->selection;
      }
    } else if (fresh_origin_empty_selection) {
      primary_selection_baseline = current ? current : unreadable_identity;
      previous_selection.reset();
    } else {
      if (previous_selection && previous_selection->requires_fresh_text_input &&
          !current) {
        outcome.rejection_stage =
            !clipboard_->is_open()     ? "retained_lineage_clipboard_transport"
            : previous_context_matches ? "retained_lineage_stale_input"
                                       : "retained_lineage_context";
      } else {
        outcome.rejection_stage = current ? "retained_selection_untrusted"
                                          : "retained_selection_unreadable";
      }
      return outcome;
    }
  }
  const bool retained_active_selection_admitted =
      word && initial_editor && !collapsed_editor_range(*initial_editor) &&
      previous_context_admitted && previous_selection && lease->valid() &&
      primary_selection_baseline &&
      same_selection_identity(previous_selection->selection,
                              *primary_selection_baseline) &&
      previous_selection->focus_window == *initial_focus &&
      previous_selection->session_generation == lease->generation() &&
      previous_selection->editor_token == outcome.editor_token &&
      previous_selection->editor_child == editor_child &&
      previous_selection->requires_fresh_text_input &&
      initial_editor->range.start >= 0 &&
      initial_editor->range.end > initial_editor->range.start &&
      !previous_selection->selection.text.empty() &&
      g_utf8_validate(
          previous_selection->selection.text.data(),
          static_cast<gssize>(previous_selection->selection.text.size()),
          nullptr) &&
      initial_editor->range.end - initial_editor->range.start ==
          g_utf8_strlen(
              previous_selection->selection.text.data(),
              static_cast<gssize>(previous_selection->selection.text.size())) &&
      [&] {
        gchar *hash = g_compute_checksum_for_data(
            G_CHECKSUM_SHA256,
            reinterpret_cast<const guchar *>(
                previous_selection->selection.text.data()),
            previous_selection->selection.text.size());
        const bool exact = initial_editor->range.sha256 == hash;
        g_free(hash);
        return exact;
      }();
  if (word && initial_editor && !collapsed_editor_range(*initial_editor) &&
      !retained_active_selection_admitted) {
    outcome.rejection_stage = "editor_selection_active";
    return outcome;
  }
  bool preparation_lineage_revoked = false;
  const auto retire_retained_context = [&] {
    if (previous_context_admitted) {
      previous_selection.reset();
      previous_context_admitted = false;
    }
    if (current_receipt_active) {
      retained_word_selection_.reset();
    }
  };
  const auto invalidate_retained_context = [&](bool revoke_preparation = true) {
    if (previous_context_admitted || current_receipt_active ||
        outcome.status == WordEditStatus::PreparedNotReplayed) {
      revoke_word_context();
    }
    if (revoke_preparation &&
        outcome.status == WordEditStatus::PreparedNotReplayed) {
      preparation_lineage_revoked = true;
    }
    retire_retained_context();
  };
  const auto preserve_previous_context = [&] {
    if (previous_context_admitted) {
      retained_word_selection_ = std::move(previous_selection);
      previous_context_admitted = false;
    }
  };
  const auto observation_failure_invalidates =
      [&](x11_detail::XcbOperationResult result,
          bool interrupted_wait_is_safe) {
        return !interrupted_wait_is_safe ||
               result != x11_detail::XcbOperationResult::TimedOut;
      };
  outcome.rejection_stage = "pointer";
  auto pointer = reply<xcb_query_pointer_reply_t>(
      connection, xcb_query_pointer(connection.get(), *initial_focus).sequence,
      deadline);
  if (!pointer) {
    invalidate_retained_context();
    return outcome;
  }
  outcome.source_layout = initial_state->group;
  outcome.target_layout =
      request.target_layout < 0 ? initial_state->group : request.target_layout;
  if (outcome.terminal_history && terminal_target >= 0)
    outcome.target_layout = terminal_target;
  outcome.session_generation = lease->generation();
  outcome.focused_window = *initial_focus;
  outcome.observed_layout = initial_state->group;
  int group = initial_state->group;
  bool cancelled = false;
  const auto renew_budget = [&](auto budget) {
    const auto now = Clock::now();
    if (now >= deadline || now >= hard_deadline) {
      return false;
    }
    deadline = std::min(hard_deadline, now + budget);
    return true;
  };
  const auto begin_phase_budget = [&](auto budget, Deadline phase_limit) {
    const auto now = Clock::now();
    const auto limit = std::min(hard_deadline, phase_limit);
    if (now >= limit) {
      return false;
    }
    deadline = std::min(limit, now + budget);
    return true;
  };
  const auto wait = [&](Deadline until) {
    if (cancelled || Clock::now() >= deadline) {
      return false;
    }
    if (wait_) {
      try {
        cancelled = !wait_(std::min(until, deadline));
      } catch (...) {
        cancelled = true;
      }
    } else if (until > Clock::now()) {
      std::this_thread::sleep_until(std::min(until, deadline));
    }
    return !cancelled && Clock::now() < deadline;
  };
  enum class StableContextFailure {
    None,
    Wait,
    Session,
    FocusObservation,
    FocusChanged,
    PointerObservation,
    PointerChanged,
    KeyboardChanged,
  };
  StableContextFailure stable_context_failure = StableContextFailure::None;
  std::optional<x11_detail::XcbOperationResult>
      stable_context_observation_result;
  std::optional<x11_detail::XcbOperationResult> diagnostic_focus_result;
  std::optional<xcb_window_t> diagnostic_focus_reply;
  bool focus_return_pending = false;
  bool settlement_poll_expired = false;
  const auto handle_stable_observation_failure =
      [&](x11_detail::XcbOperationResult result, bool interrupted_wait_is_safe,
          bool retain_on_timeout) {
        if (!observation_failure_invalidates(result, interrupted_wait_is_safe))
          return;
        if (result == x11_detail::XcbOperationResult::TimedOut &&
            retain_on_timeout && connection.is_open() && lease->valid() &&
            !cancelled && !focus_return_pending) {
          retire_retained_context();
        } else {
          invalidate_retained_context();
        }
      };
  const auto stable_context_matches = [&](bool interrupted_wait_is_safe = false,
                                          bool allow_focus_transition = false,
                                          bool retain_on_timeout = false) {
    const bool settling_receipt = current_receipt_active &&
                                  outcome.status == WordEditStatus::Dispatched;
    bool observation_expired = false;
    auto *const report_observation_expiry =
        retain_on_timeout &&
                outcome.status == WordEditStatus::PreparedNotReplayed
            ? &observation_expired
            : nullptr;
    const auto handle_stable_poll_failure = [&] {
      if (observation_expired &&
          stable_context_failure == StableContextFailure::FocusObservation &&
          !cancelled && !focus_return_pending) {
        constexpr auto timed_out = x11_detail::XcbOperationResult::TimedOut;
        stable_context_observation_result = timed_out;
        handle_stable_observation_failure(timed_out, interrupted_wait_is_safe,
                                          retain_on_timeout);
      } else {
        invalidate_retained_context();
      }
    };
    stable_context_failure = StableContextFailure::None;
    stable_context_observation_result.reset();
    diagnostic_focus_result.reset();
    diagnostic_focus_reply.reset();
    if (!wait(Clock::now())) {
      stable_context_failure = StableContextFailure::Wait;
      if (!interrupted_wait_is_safe) {
        retire_retained_context();
      }
      return false;
    }
    if (!connection.is_open() || !lease->valid()) {
      stable_context_failure = StableContextFailure::Session;
      invalidate_retained_context();
      return false;
    }
    if (allow_focus_transition &&
        !keyboard_binding.drain_focus_transition(connection, deadline,
                                                 report_observation_expiry)) {
      stable_context_failure = (!connection.is_open() || !lease->valid())
                                   ? StableContextFailure::Session
                                   : StableContextFailure::FocusObservation;
      handle_stable_poll_failure();
      return false;
    }
    x11_detail::XcbOperationResult focus_result{};
    std::uint32_t focus_sequence = 0;
    auto current_focus =
        focus(connection, deadline, &focus_result, retain_on_timeout,
              &diagnostic_focus_reply, &focus_sequence);
    diagnostic_focus_result = focus_result;
    if (!current_focus) {
      stable_context_failure = StableContextFailure::FocusObservation;
      stable_context_observation_result = focus_result;
      handle_stable_observation_failure(focus_result, interrupted_wait_is_safe,
                                        retain_on_timeout);
      return false;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    *current_focus = punto_e2e_observed_cleanup_focus(*current_focus);
#endif
    const bool focus_changed = current_focus != initial_focus;
    if (focus_changed && !allow_focus_transition) {
      stable_context_failure = StableContextFailure::FocusChanged;
      invalidate_retained_context();
      return false;
    }
    if (focus_changed) {
      focus_return_pending = true;
    }
    if (settling_receipt && Clock::now() >= deadline)
      return false;
    x11_detail::XcbOperationResult pointer_result{};
    const auto pointer_sequence =
        xcb_query_pointer(connection.get(), *initial_focus).sequence;
    auto current =
        retain_on_timeout
            ? read_reply<xcb_query_pointer_reply_t>(
                  connection, pointer_sequence, deadline, &pointer_result)
            : reply<xcb_query_pointer_reply_t>(connection, pointer_sequence,
                                               deadline, &pointer_result);
    constexpr std::uint16_t buttons = XCB_BUTTON_MASK_1 | XCB_BUTTON_MASK_2 |
                                      XCB_BUTTON_MASK_3 | XCB_BUTTON_MASK_4 |
                                      XCB_BUTTON_MASK_5;
    if (!current) {
      stable_context_failure = StableContextFailure::PointerObservation;
      stable_context_observation_result = pointer_result;
      handle_stable_observation_failure(
          pointer_result, interrupted_wait_is_safe, retain_on_timeout);
      return false;
    }
    const bool matches = current->root_x == pointer->root_x &&
                         current->root_y == pointer->root_y &&
                         (current->mask & buttons) == (pointer->mask & buttons);
    if (!matches) {
      stable_context_failure = StableContextFailure::PointerChanged;
      invalidate_retained_context();
      return false;
    }
    if (focus_changed) {
      stable_context_failure = StableContextFailure::FocusChanged;
      return false;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (current_receipt_active && punto_e2e_expire_post_dispatch_poll())
      deadline = Clock::now();
#endif
    // Core state exposes effective modifiers in bits 0-7 and group in 13-14.
    // A later XKB reply cannot erase a change already visible here.
    if (settling_receipt &&
        (static_cast<std::uint8_t>(current->mask) != initial_state->locked_mods ||
         ((current->mask >> 13U) & 3) != group)) {
      stable_context_failure = StableContextFailure::KeyboardChanged;
      invalidate_retained_context();
      return false;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (allow_focus_transition && retain_on_timeout &&
        !interrupted_wait_is_safe &&
        outcome.status == WordEditStatus::PreparedNotReplayed &&
        Clock::now() < deadline && punto_e2e_expire_layout_poll()) {
      std::this_thread::sleep_until(deadline);
    }
#endif
    if (allow_focus_transition) {
      if (!keyboard_binding.confirm_focus_at(connection, focus_sequence,
                                             deadline,
                                             report_observation_expiry)) {
        if (keyboard_binding.focus_lost()) {
          focus_return_pending = true;
          stable_context_failure = StableContextFailure::FocusChanged;
        } else {
          stable_context_failure = (!connection.is_open() || !lease->valid())
                                       ? StableContextFailure::Session
                                       : StableContextFailure::FocusObservation;
          handle_stable_poll_failure();
        }
        return false;
      }
    } else if (!keyboard_binding.poll_valid(
                   connection, deadline,
                   settling_receipt ? &settlement_poll_expired : nullptr,
                   report_observation_expiry)) {
      if (settlement_poll_expired && lease->valid() && !focus_return_pending)
        return false;
      stable_context_failure = (!connection.is_open() || !lease->valid())
                                   ? StableContextFailure::Session
                               : keyboard_binding.focus_lost()
                                   ? StableContextFailure::FocusChanged
                                   : StableContextFailure::FocusObservation;
      handle_stable_poll_failure();
      return false;
    }
    focus_return_pending = false;
    return true;
  };
  KeyboardStateSnapshot context_keyboard_snapshot{};
  std::optional<x11_detail::XcbOperationResult> context_layout_result;
  const auto report_context_failure = [&](std::string_view stage) {
    std::fprintf(
        stderr,
        "[punto] selection admission stage=%.*s context_result=%d "
        "xkb_result=%d group=%d expected_group=%d mods=%u base_mods=%u "
        "latched_mods=%u locked_mods=%u expected_locks=%u base_group=%d "
        "latched_group=%d buttons=%u remaining_us=%lld "
        "focus_result=%d focus_reply=%lld\n",
        static_cast<int>(stage.size()), stage.data(),
        static_cast<int>(stable_context_failure),
        context_layout_result ? static_cast<int>(*context_layout_result) : -1,
        context_layout_result ==
                std::optional{x11_detail::XcbOperationResult::Success}
            ? context_keyboard_snapshot.group
            : -1,
        group, static_cast<unsigned>(context_keyboard_snapshot.mods),
        static_cast<unsigned>(context_keyboard_snapshot.base_mods),
        static_cast<unsigned>(context_keyboard_snapshot.latched_mods),
        static_cast<unsigned>(context_keyboard_snapshot.locked_mods),
        static_cast<unsigned>(initial_state->locked_mods),
        static_cast<int>(context_keyboard_snapshot.base_group),
        static_cast<int>(context_keyboard_snapshot.latched_group),
        static_cast<unsigned>(context_keyboard_snapshot.pointer_buttons),
        static_cast<long long>(
            std::chrono::duration_cast<std::chrono::microseconds>(deadline -
                                                                  Clock::now())
                .count()),
        diagnostic_focus_result ? static_cast<int>(*diagnostic_focus_result)
                                : -1,
        diagnostic_focus_reply ? static_cast<long long>(*diagnostic_focus_reply)
                               : -1);
  };
  const auto context_matches = [&](bool interrupted_wait_is_safe = false,
                                   bool retain_on_timeout = false) {
    context_keyboard_snapshot = {};
    context_layout_result.reset();
    if (!stable_context_matches(interrupted_wait_is_safe, false,
                                retain_on_timeout)) {
      report_context_failure(outcome.rejection_stage);
      return false;
    }
    const bool settling_receipt = current_receipt_active &&
                                  outcome.status == WordEditStatus::Dispatched;
    if (settling_receipt) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      punto_e2e_after_word_dispatch(true);
#endif
      if (Clock::now() >= deadline)
        return false;
    }
    x11_detail::XcbOperationResult layout_result{};
    // Settlement reads must keep the input fence from the completed edit.
    const auto observed = settling_receipt
                              ? idle_layout(connection, allowed_locks, deadline,
                                            &layout_result,
                                            &context_keyboard_snapshot,
                                            retain_on_timeout)
                              : idle_layout(connection, keyboard_binding,
                                            allowed_locks, deadline,
                                            &layout_result,
                                            &context_keyboard_snapshot,
                                            retain_on_timeout);
    context_layout_result = layout_result;
    if (!observed) {
      if (observation_failure_invalidates(layout_result,
                                          interrupted_wait_is_safe)) {
        invalidate_retained_context();
      }
      report_context_failure(outcome.rejection_stage);
      return false;
    }
    const bool matches =
        observed ==
        std::optional{IdleKeyboardState{group, initial_state->locked_mods}};
    if (!matches) {
      invalidate_retained_context();
      report_context_failure(outcome.rejection_stage);
    }
    return matches;
  };
  const auto stroke_map_matches = [&](std::optional<Deadline> limit =
                                          std::nullopt) {
    const auto map_deadline = limit ? std::min(deadline, *limit) : deadline;
    if (!keyboard_binding.poll_valid(connection, map_deadline) ||
        keyboard->xkb_map_identity.empty() || Clock::now() >= map_deadline) {
      return false;
    }
    return xkb_map_matching_identity(connection, keyboard->xkb_map_identity,
                                     map_deadline, true) != nullptr &&
           keyboard_binding.poll_valid(connection, map_deadline);
  };
  enum class HotkeyKeysResult { Clear, Foreign, ObservationFailed };
  const auto hotkey_keys = [&] {
    const auto keys = read_reply<xcb_query_keymap_reply_t>(
        connection, xcb_query_keymap(connection.get()).sequence, deadline);
    if (!keys) {
      return HotkeyKeysResult::ObservationFailed;
    }
    for (unsigned int key = min_keycode; key <= max_keycode; ++key) {
      const bool down = (keys->keys[key / 8U] & (1U << (key % 8U))) != 0;
      if (down) {
        return HotkeyKeysResult::Foreign;
      }
    }
    return HotkeyKeysResult::Clear;
  };
  const auto observe_transition_raw_keys =
      [&](bool validate, std::span<const ExpectedRawKey> expected_keys = {},
          bool allow_e2e_layout_keys = true) {
        return keyboard_binding.observe_raw_keys(
            connection, deadline, validate, expected_keys, allow_e2e_layout_keys);
      };
  const auto drain_preflight_raw_keys = [&] {
    return observe_transition_raw_keys(false, {}, false);
  };
  bool validate_transition_raw_keys = false;
  bool post_bridge_keymap_connection_lost = false;
  const auto ensure_layout = [&](int target, bool use_cleanup_budget = false) {
    const bool changed_group = target != group;
    const Deadline layout_deadline =
        use_cleanup_budget ? std::min(hard_deadline, deadline)
                           : hard_deadline - kDesktopLayoutCleanupBudget;
    if (use_cleanup_budget ? Clock::now() >= layout_deadline
                           : !renew_budget(kLayoutTransitionBudget)) {
      outcome.rejection_stage = "layout_transition_budget";
      return false;
    }
    if (!context_matches()) {
      outcome.rejection_stage = "layout_transition_context_before";
      return false;
    }
    const bool verify_raw_keys = validate_transition_raw_keys ||
                                 keyboard_binding.continuous_strokes();
    if (verify_raw_keys) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      if (validate_transition_raw_keys)
        punto_e2e_before_raw_key_observation();
#endif
      const auto history = drain_preflight_raw_keys();
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      if (validate_transition_raw_keys)
        punto_e2e_after_raw_key_observation();
#endif
      if (history != RawKeyHistoryResult::Clear) {
        outcome.rejection_stage =
            history == RawKeyHistoryResult::Failed
                ? "layout_transition_raw_key_observation"
                : "layout_bridge_raw_key_preflight";
        invalidate_retained_context();
        return false;
      }
    }
    keyboard_binding.set_layout_raw_key_window(changed_group);
    const auto bridge_input_clear = [&] {
      return changed_group
                 ? keyboard_binding.drain_focus_transition(connection,
                                                           layout_deadline)
                 : keyboard_binding.poll_valid(connection, layout_deadline);
    };
    const auto bridge_wait = [&](Deadline until) {
      if (cancelled || !bridge_input_clear())
        return false;
      if (!wait_) {
        if (until > Clock::now())
          std::this_thread::sleep_until(std::min(until, layout_deadline));
        return bridge_input_clear();
      }
      try {
        cancelled = !wait_(std::min(until, layout_deadline));
      } catch (...) {
        cancelled = true;
      }
      return !cancelled && bridge_input_clear();
    };
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_set_layout_connection(connection.get());
#endif
    const DesktopLayoutResult bridge = desktop_layout_->switch_to(
        lease->info(), group, target, layout_deadline, bridge_wait);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_set_layout_connection(nullptr);
#endif
    if (bridge.status == DesktopLayoutStatus::Applied ||
        bridge.status == DesktopLayoutStatus::RequestedUnresolved) {
      outcome.layout_transition =
          DesktopLayoutTransitionState::RequestedUnresolved;
    }
    outcome.rejection_stage = bridge.stage;
    if (keyboard_binding.intervening_input_rejected()) {
      outcome.rejection_stage = "layout_bridge_foreign_key";
      invalidate_retained_context();
      return false;
    }
    if (bridge.status != DesktopLayoutStatus::Applied &&
        bridge.status != DesktopLayoutStatus::Verified) {
      if (bridge.status == DesktopLayoutStatus::RequestedUnresolved)
        preserve_previous_context();
      else {
        keyboard_binding.set_layout_raw_key_window(false);
        retire_retained_context();
      }
      return false;
    }
    deadline = layout_deadline;
    std::optional<Deadline> bridge_target_idle_since;
    for (;;) {
      if (!stable_context_matches(
              false,
              outcome.layout_transition ==
                  DesktopLayoutTransitionState::RequestedUnresolved,
              true)) {
        const bool observation_timed_out =
            stable_context_observation_result ==
                std::optional{x11_detail::XcbOperationResult::TimedOut} &&
            (stable_context_failure == StableContextFailure::FocusObservation ||
             (stable_context_failure ==
                  StableContextFailure::PointerObservation &&
              !focus_return_pending));
        outcome.rejection_stage = keyboard_binding.intervening_input_rejected()
                ? "layout_bridge_foreign_key"
                :
            (stable_context_failure == StableContextFailure::Wait ||
             observation_timed_out) &&
                    !cancelled && Clock::now() >= layout_deadline
                ? "layout_bridge_xkb_timeout"
                : "layout_bridge_context_after";
        report_context_failure(outcome.rejection_stage);
        return false;
      }
      x11_detail::XcbOperationResult layout_result{};
      const auto observed =
          idle_layout(connection, keyboard_binding, allowed_locks, deadline,
                      &layout_result, nullptr, true);
      if (!observed) {
        outcome.rejection_stage =
            layout_result == x11_detail::XcbOperationResult::TimedOut
                ? "layout_bridge_xkb_observation_timeout"
                : "layout_bridge_xkb_state";
        if (observation_failure_invalidates(layout_result, true) ||
            !connection.is_open() || !lease->valid()) {
          invalidate_retained_context();
        } else {
          retire_retained_context();
        }
        return false;
      }
      if (observed->locked_mods != initial_state->locked_mods) {
        outcome.rejection_stage = "layout_bridge_xkb_state";
        invalidate_retained_context();
        return false;
      }
      if (observed->group != target) {
        if (observed->group != group) {
          outcome.rejection_stage = "layout_bridge_xkb_diverged";
          invalidate_retained_context();
          return false;
        }
        bridge_target_idle_since.reset();
      } else if (!bridge_target_idle_since) {
        bridge_target_idle_since = Clock::now();
      } else if (Clock::now() - *bridge_target_idle_since >=
                 kFastLayoutClientSettle) {
        const auto fresh_keyboard = make_keyboard_plan(connection, deadline);
        if (!fresh_keyboard) {
          post_bridge_keymap_connection_lost = !connection.is_open();
          outcome.rejection_stage = "layout_bridge_keymap_changed";
          invalidate_retained_context(!post_bridge_keymap_connection_lost);
          return false;
        }
        const auto history = verify_raw_keys ? observe_transition_raw_keys(true)
                                             : RawKeyHistoryResult::Clear;
        if (*fresh_keyboard != *keyboard ||
            history != RawKeyHistoryResult::Clear ||
            !keyboard_binding.poll_valid(connection, deadline) ||
            (verify_raw_keys &&
             keyboard_binding.intervening_input_rejected())) {
          outcome.rejection_stage =
              (*fresh_keyboard != *keyboard || keyboard_binding.invalidated())
                  ? "layout_bridge_keymap_changed"
              : keyboard_binding.focus_lost() ? "layout_bridge_context_after"
                                              : "layout_bridge_foreign_key";
          invalidate_retained_context();
          return false;
        }
        keyboard_binding.set_layout_raw_key_window(false);
        group = target;
        outcome.observed_layout = target;
        outcome.layout_transition =
            DesktopLayoutTransitionState::TargetObserved;
        deadline = std::min(hard_deadline, Clock::now() + kMacroBudget);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
        if (changed_group && !use_cleanup_budget) {
          punto_e2e_after_replay_layout(
              std::chrono::duration_cast<std::chrono::nanoseconds>(
                  hard_deadline.time_since_epoch())
                  .count());
        }
#endif
        return true;
      }
      if (!bridge_wait(Clock::now() + std::chrono::milliseconds{1})) {
        outcome.rejection_stage =
            cancelled ? "layout_bridge_cancelled" : "layout_bridge_xkb_timeout";
        retire_retained_context();
        return false;
      }
    }
  };

  // Forwarded input can reach X after our local key-up bookkeeping.
  const auto wait_for_key_release = [&] {
    for (;;) {
      if (!context_matches())
        return false;
      x11_detail::XcbOperationResult operation_result{};
      const auto keys = reply<xcb_query_keymap_reply_t>(
          connection, xcb_query_keymap(connection.get()).sequence, deadline,
          &operation_result);
      if (!keys) {
        invalidate_retained_context();
        return false;
      }
      if (std::ranges::all_of(keys->keys,
                              [](auto byte) { return byte == 0; })) {
        return true;
      }
      if (!wait(Clock::now() + std::chrono::milliseconds{1})) {
        retire_retained_context();
        return false;
      }
    }
  };
  outcome.rejection_stage = "key_release";
  if (!wait_for_key_release())
    return outcome;
  outcome.rejection_stage = "context_changed";
  if (!context_matches()) {
    if (inverse) {
      return reject_stale_inverse();
    }
    return outcome;
  }

  std::optional<SelectionSnapshot> previous_clipboard;
  const auto snapshot_clipboard = [&] {
    outcome.rejection_stage = "clipboard_snapshot_targets";
    previous_clipboard =
        clipboard_->capture_payload(Selection::Clipboard, deadline);
    if (!previous_clipboard) {
      return false;
    }
    outcome.rejection_stage = "clipboard_snapshot_budget";
    if (!clipboard_time()) {
      return false;
    }
    return true;
  };
  const auto cleanup_raw_history_matches = [&](RawKeyHistoryResult history) {
    if (history == RawKeyHistoryResult::Clear)
      return true;
    outcome.rejection_stage = history == RawKeyHistoryResult::Foreign
                                  ? "layout_cleanup_foreign_raw_key"
                              : history == RawKeyHistoryResult::Failed
                                  ? "layout_cleanup_raw_key_observation"
                                  : "layout_cleanup_raw_key_incomplete";
    invalidate_retained_context();
    return false;
  };
  const auto cleanup_context_matches = [&](bool expect_cleanup_right = false) {
    if (outcome.layout_transition !=
        DesktopLayoutTransitionState::RequestedUnresolved) {
      if (!context_matches(true, true)) {
        if (keyboard_binding.intervening_input_rejected())
          return cleanup_raw_history_matches(RawKeyHistoryResult::Foreign);
        return false;
      }
      return !expect_cleanup_right ||
             cleanup_raw_history_matches(observe_transition_raw_keys(true));
    }
    std::optional<Deadline> idle_since;
    std::optional<int> stable_group;
    while (Clock::now() + kClipboardBudget < deadline) {
      if (!stable_context_matches(true, true, true)) {
        if (keyboard_binding.intervening_input_rejected())
          return cleanup_raw_history_matches(RawKeyHistoryResult::Foreign);
        if (stable_context_failure == StableContextFailure::FocusChanged) {
          if (wait(Clock::now() + std::chrono::milliseconds{1})) {
            continue;
          }
        }
        if (focus_return_pending) {
          invalidate_retained_context();
        }
        return false;
      }
      x11_detail::XcbOperationResult layout_result{};
      const auto observed =
          idle_layout(connection, keyboard_binding, allowed_locks, deadline,
                      &layout_result, nullptr, true);
      if (!observed) {
        if (observation_failure_invalidates(layout_result, true) ||
            !connection.is_open() || !lease->valid()) {
          invalidate_retained_context();
        } else {
          retire_retained_context();
        }
        return false;
      }
      if (observed->locked_mods != initial_state->locked_mods ||
          (observed->group != group &&
           observed->group != outcome.target_layout)) {
        invalidate_retained_context();
        return false;
      }
      const auto keys = hotkey_keys();
      if (keys == HotkeyKeysResult::Foreign ||
          keys == HotkeyKeysResult::ObservationFailed) {
        invalidate_retained_context();
        return false;
      }
      if (!stable_group || *stable_group != observed->group) {
        stable_group = observed->group;
        idle_since = Clock::now();
      } else if (idle_since &&
                 Clock::now() - *idle_since >= kFastLayoutClientSettle) {
        const auto history =
            (validate_transition_raw_keys || expect_cleanup_right)
                ? observe_transition_raw_keys(true)
                : RawKeyHistoryResult::Clear;
        if (!cleanup_raw_history_matches(history)) {
          return false;
        }
        group = observed->group;
        outcome.observed_layout = group;
        if (group == outcome.target_layout) {
          outcome.layout_transition =
              DesktopLayoutTransitionState::TargetObserved;
        }
        return true;
      }
      if (!wait(Clock::now() + std::chrono::milliseconds{1})) {
        return false;
      }
    }
    if (focus_return_pending) {
      invalidate_retained_context();
    }
    return false;
  };
  bool prepared_selection_foreign = false;
  const auto cleanup_selection = [&](const SelectionRead &prepared,
                                     Deadline cleanup_limit) {
    if (prepared_selection_foreign) {
      invalidate_retained_context();
      return false;
    }
    if (keyboard_binding.intervening_input_rejected()) {
      if (validate_transition_raw_keys)
        return cleanup_raw_history_matches(RawKeyHistoryResult::Foreign);
      invalidate_retained_context();
      return false;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    hard_deadline = Deadline{
        std::chrono::nanoseconds{punto_e2e_prepared_cleanup_hard_deadline(
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                hard_deadline.time_since_epoch())
                .count())}};
    const auto fixture_pause =
        std::chrono::nanoseconds{punto_e2e_layout_cleanup_phase(1)};
    hard_deadline += fixture_pause;
    cleanup_limit += fixture_pause;
#endif
    deadline = std::min(
        {hard_deadline, cleanup_limit, Clock::now() + kSelectionCleanupBudget});
    if (!clipboard_time()) {
      return false;
    }
    if (!cleanup_context_matches()) {
      return false;
    }
    if (!stroke_map_matches() || !clipboard_time()) {
      return false;
    }
    const auto proof_started = Clock::now();
    std::uint64_t range_observed_us = 0;
    if (initial_editor) {
      auto observed = observe_gui(deadline);
      gchar *hash = g_compute_checksum_for_data(
          G_CHECKSUM_SHA256,
          reinterpret_cast<const guchar *>(prepared.text.data()),
          prepared.text.size());
      const bool exact =
          observed.status == AccessibleStatus::Observed &&
          observed.range.start >= 0 &&
          observed.range.end == initial_editor->caret &&
          observed.range.end - observed.range.start ==
              g_utf8_strlen(prepared.text.data(),
                            static_cast<gssize>(prepared.text.size())) &&
          observed.range.sha256 == hash;
      g_free(hash);
      if (!exact || !editor_matches(observed.range, &range_observed_us)) {
        invalidate_retained_context();
        return false;
      }
    } else {
      const auto current =
          clipboard_->get_text_with_owner(Selection::Primary, deadline);
      if (!current || !same_selection(prepared, *current)) {
        invalidate_retained_context();
        return false;
      }
    }
    const auto cleanup_admit_until =
        initial_editor ? observation_valid_until(range_observed_us, deadline)
                       : bounded_admit_until(proof_started, deadline);
    if (!cleanup_admit_until || !lease->valid() || cancelled) {
      return false;
    }
    if (validate_transition_raw_keys &&
        outcome.layout_transition != DesktopLayoutTransitionState::NotRequested &&
        !cleanup_raw_history_matches(observe_transition_raw_keys(true))) {
      return false;
    }
    if (!keyboard_binding.poll_valid(connection, *cleanup_admit_until)) {
      invalidate_retained_context();
      return false;
    }
    if (!tap(connection, keyboard_binding, kRight, false, deadline, false,
             nullptr, nullptr, nullptr, nullptr, *cleanup_admit_until)) {
      return false;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    const auto phase3_fixture_pause =
        std::chrono::nanoseconds{punto_e2e_layout_cleanup_phase(3)};
    hard_deadline += phase3_fixture_pause;
    deadline += phase3_fixture_pause;
#endif
    return true;
  };
  const auto cleanup_and_retain =
      [&](std::unique_ptr<RetainedWordSelection> &receipt, bool mark_rejected,
          Deadline cleanup_limit) {
        if (held_tab_paste && mark_rejected) {
          std::fprintf(
              stderr,
              "[punto] Held Tab refusal status=%d stage=%.*s "
              "remaining_ms=%lld\n",
              static_cast<int>(outcome.status),
              static_cast<int>(outcome.rejection_stage.size()),
              outcome.rejection_stage.data(),
              static_cast<long long>(
                  std::chrono::duration_cast<std::chrono::milliseconds>(
                      hard_deadline - Clock::now())
                      .count()));
        }
        if (!receipt || !cleanup_selection(receipt->selection, cleanup_limit)) {
          return false;
        }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
        if (punto_e2e_revoke_cleanup_lease()) {
          lease->revoke_for_testing();
        }
#endif
        if (!wait(Clock::now() + kSelectionClientSettle)) {
          outcome.rejection_stage = "layout_cleanup_settle_timeout";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
          punto_e2e_cleanup_authority_rejected("timeout");
#endif
          return false;
        }
        if (!cleanup_context_matches(true)) {
          if (stable_context_failure == StableContextFailure::Session) {
            outcome.rejection_stage = "layout_cleanup_session";
          }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
          punto_e2e_cleanup_authority_rejected(
              stable_context_failure == StableContextFailure::Session
                  ? "session"
                  : "context");
#endif
          return false;
        }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
        const bool bypass_identity =
            punto_e2e_bypass_cleanup_selection_identity();
#else
        constexpr bool bypass_identity = false;
#endif
        if (!bypass_identity) {
          if (!clipboard_time()) {
            return false;
          }
          if (!clipboard_->selection_identity_matches(
                  Selection::Primary, receipt->selection, deadline)) {
            invalidate_retained_context();
            outcome.rejection_stage = "layout_cleanup_selection_identity";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
            punto_e2e_cleanup_authority_rejected("selection-identity");
#endif
            return false;
          }
        }
        if (mark_rejected) {
          outcome.status = WordEditStatus::Rejected;
        }
        if (preparation_lineage_revoked || focus_return_pending) {
          return true;
        }
        retained_word_selection_ = std::move(receipt);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
        punto_e2e_cleanup_receipt_retained();
#endif
        return true;
      };

  const auto finish_layout = [&] {
    return ensure_layout(outcome.target_layout);
  };
  const auto settle_layout_client = [&](Deadline since = Clock::now()) {
    // Client propagation must not consume the editor verification interval.
    // renew_budget still caps both phases at the original macro deadline.
    return renew_budget(kExtendedLayoutClientSettle + kMacroBudget) &&
           wait(since + kExtendedLayoutClientSettle);
  };
  // A shell expansion or a changed input context can leave a different word
  // at the cursor. Check the visible boundary twice before counted erasure.
  DesktopLayoutClient::TerminalPeer terminal_peer{wait_peer_};
  const auto terminal_digest = [](std::string_view suffix) {
    gchar *hash = g_compute_checksum_for_data(
        G_CHECKSUM_SHA256, reinterpret_cast<const guchar *>(suffix.data()),
        suffix.size());
    std::string digest{hash};
    g_free(hash);
    return digest;
  };
  const auto observe_terminal_suffix = [&](const AccessibleRange &range,
                                           bool *stale_echo = nullptr)
      -> std::optional<AccessibleObservation> {
    const auto pid = application_pid(connection, *initial_focus, deadline);
    if (!pid ||
        (terminal_origin && *pid != terminal_origin->provider_pid) ||
        !context_matches())
      return std::nullopt;
    const auto &expected_token =
        terminal_origin ? terminal_origin->token : request.expected_editor_token;
    auto verified = desktop_layout_->observe_editor(
        lease->info(), *pid, deadline, wait_, expected_token, range,
        AccessibleScope::Terminal, false, &terminal_peer);
    if (stale_echo)
      *stale_echo = verified.status == AccessibleStatus::Stale &&
                    !expected_token.empty();
    if (verified.status != AccessibleStatus::Observed ||
        verified.token.empty() || !lease->valid() ||
        !keyboard_binding.poll_valid(connection, deadline))
      return std::nullopt;
    return verified;
  };
  const auto terminal_matches = [&](bool *stale_echo = nullptr) {
    const auto length = utf8_codepoint_count(request.expected);
    if (length == 0 || length > kAccessibleWordSelectionCharacters)
      return false;
    auto verified = observe_terminal_suffix(
        {0, static_cast<gint>(length), terminal_digest(request.expected)}, stale_echo);
    if (!verified || (terminal_origin && terminal_origin->caret != verified->caret) ||
        !position_matches(*verified))
      return false;
    outcome.editor_token = verified->token;
    remember_position(*verified);
    terminal_origin = std::move(*verified);
    if (active_editor_token_.empty()) {
      active_editor_token_ = terminal_origin->token;
    }
    return true;
  };
  const auto terminal_child_observed = [&]() -> std::optional<std::uint64_t> {
    if (!terminal_origin || !lease->valid() || !context_matches())
      return std::nullopt;
    const auto observed = desktop_layout_->observe_editor(
        lease->info(), terminal_origin->provider_pid, deadline, wait_,
        terminal_origin->token, std::nullopt, AccessibleScope::Child, false,
        &terminal_peer);
    if (observed.status != AccessibleStatus::Observed ||
        !observed.terminal_child || !lease->valid() ||
        observed.provider_pid != terminal_origin->provider_pid ||
        observed.token != terminal_origin->token ||
        !keyboard_binding.poll_valid(connection, deadline))
      return std::nullopt;
    return observed.observed_us;
  };
  const auto terminal_child_matches = [&](Deadline *admit_until = nullptr,
                                          bool *expired = nullptr) {
    if (admit_until != nullptr)
      *admit_until = {};
    if (expired != nullptr)
      *expired = false;
    const auto observed_us = terminal_child_observed();
    if (!observed_us)
      return false;
    if (admit_until != nullptr) {
      const auto valid_until = observation_valid_until(
          *observed_us, deadline, kSelectionClientSettle, expired);
      if (!valid_until ||
          !keyboard_binding.poll_valid(connection, *valid_until))
        return false;
      *admit_until = *valid_until;
    }
    return true;
  };
  const auto retain_completed_selection = [&](const SelectionRead &source) {
    if (!clipboard_time() || !stable_context_matches(true)) {
      return;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_before_completed_selection_read();
#endif
    const auto retained =
        clipboard_->get_text_with_owner(Selection::Primary, deadline);
    if (retained && same_selection(source, *retained) &&
        stable_context_matches(true)) {
      auto retained_child = editor_child;
      if (outcome.replacement_position) {
        retained_child.second = outcome.replacement_position->object;
      }
      retained_word_selection_ = std::make_unique<RetainedWordSelection>(
          RetainedWordSelection{source, *initial_focus, lease->generation(),
                                request.text_input_sequence, false,
                                outcome.editor_token,
                                std::move(retained_child)});
      current_receipt_active = true;
    }
  };
  const auto same_accessible_editor = [&](const AccessibleObservation &seen,
                                          std::string_view object) {
    return seen.status == AccessibleStatus::Observed && lease->valid() &&
           seen.bus_epoch == initial_editor->bus_epoch &&
           seen.focus_generation == initial_editor->focus_generation &&
           seen.provider_pid == *editor_pid &&
           seen.registry_owner == initial_editor->registry_owner &&
           seen.provider == initial_editor->provider &&
           seen.token == initial_editor->token && seen.object == object;
  };
  const auto plain_selection_matches = [&](std::string_view text,
                                           std::int32_t end) {
    if (!initial_editor || !editor_pid)
      return false;
    const auto start =
        end - static_cast<std::int64_t>(utf8_codepoint_count(text));
    if (start < 0 || end <= start)
      return false;
    gchar *hash = g_compute_checksum_for_data(
        G_CHECKSUM_SHA256, reinterpret_cast<const guchar *>(text.data()),
        text.size());
    const auto proof =
        observe_gui(deadline, std::nullopt, AccessibleScope::PlainSelection);
    const bool exact = proof.range.start == start && proof.range.end == end &&
                       proof.range.sha256 == hash;
    g_free(hash);
    return exact && same_accessible_editor(proof, initial_editor->object);
  };
  const auto native_word_range =
      [&](const SelectionRead &source,
          std::optional<AccessibleRange> *observed_range = nullptr,
          std::uint64_t *observed_us = nullptr,
          std::optional<std::int32_t> paragraph_count =
              std::nullopt) -> std::optional<AccessibleRange> {
    if (observed_range)
      observed_range->reset();
    if (observed_us != nullptr)
      *observed_us = 0;
    if (!initial_editor || source.text.empty() ||
        !g_utf8_validate(source.text.data(),
                         static_cast<gssize>(source.text.size()), nullptr))
      return std::nullopt;
    const auto scope = paragraph_count
                           ? (require_boundary ? AccessibleScope::WordPosition
                                               : AccessibleScope::TypingPosition)
                           : (require_boundary ? AccessibleScope::Word
                                               : AccessibleScope::Range);
    const auto observed = observe_gui(deadline, std::nullopt, scope);
    if (observed_range && observed.status == AccessibleStatus::Observed)
      *observed_range = observed.range;
    // A retained backward selection puts the caret at its beginning.
    const auto original_end =
        std::max(initial_editor->caret, initial_editor->selection_end);
    gchar *hash = g_compute_checksum_for_data(
        G_CHECKSUM_SHA256, reinterpret_cast<const guchar *>(source.text.data()),
        source.text.size());
    const bool exact =
        observed.status == AccessibleStatus::Observed &&
        observed.object == initial_editor->object &&
        observed.range.start >= 0 && observed.range.end == original_end &&
        observed.range.end - observed.range.start ==
            g_utf8_strlen(source.text.data(),
                          static_cast<gssize>(source.text.size())) &&
        observed.range.sha256 == hash;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (!exact) {
      std::fprintf(stderr,
                   "[punto-e2e] selection_native_word status=%u caret=%d "
                   "start=%d end=%d chars=%ld hash_match=%d\n",
                   static_cast<unsigned>(observed.status),
                   initial_editor->caret, observed.range.start,
                   observed.range.end,
                   g_utf8_strlen(source.text.data(),
                                 static_cast<gssize>(source.text.size())),
                   observed.range.sha256 == hash);
    }
#endif
    g_free(hash);
    if (paragraph_count &&
        (!same_accessible_editor(observed, initial_editor->object) ||
         observed.observed_us == 0 ||
         observed.character_count != *paragraph_count ||
         observed.range.end > observed.character_count ||
         observed.range.start >= observed.range.end ||
         observed.selection_start != observed.range.start ||
         observed.selection_end != observed.range.end ||
         (observed.caret != observed.range.start &&
          observed.caret != observed.range.end) ||
         (!require_boundary &&
          (observed.initial_caret != observed.caret ||
           observed.initial_character_count != observed.character_count ||
           observed.typing_gap_opened))))
      return std::nullopt;
    if (exact && observed_us != nullptr)
      *observed_us = observed.observed_us;
    return exact ? std::optional{observed.range} : std::nullopt;
  };
  const auto confirm_text_before_caret =
      [&](std::string_view object, const AccessibleObservation &position,
          std::int32_t start, std::string_view text, Deadline until,
          AccessibleObservation &seen) {
        gchar *hash = g_compute_checksum_for_data(
            G_CHECKSUM_SHA256, reinterpret_cast<const guchar *>(text.data()),
            text.size());
        const AccessibleRange span{start, position.caret, hash};
        g_free(hash);
        seen = observe_gui(until, span, AccessibleScope::TypingPosition);
        return same_accessible_editor(seen, object) &&
               seen.caret == span.end && seen.initial_caret == span.end &&
               seen.selection_start == span.end && seen.selection_end == span.end &&
               seen.range.start == span.start && seen.range.end == span.end &&
               seen.range.sha256 == span.sha256 && !seen.typing_gap_opened &&
               seen.character_count == position.character_count &&
               seen.initial_character_count == seen.character_count;
      };
  const auto paragraph_selection_proof =
      [&](std::string_view object, const AccessibleRange &range,
          std::optional<std::int32_t> original_count = std::nullopt)
          -> std::optional<AccessibleObservation> {
    auto seen = observe_gui(
        deadline, std::nullopt, AccessibleScope::TypingPosition);
    if (!same_accessible_editor(seen, object) || range.start < 0 ||
        range.end <= range.start || seen.character_count < range.end ||
        (original_count && seen.character_count != *original_count) ||
        (seen.caret != range.start && seen.caret != range.end) ||
        seen.selection_start != range.start || seen.selection_end != range.end ||
        seen.range.start != range.start || seen.range.end != range.end ||
        seen.range.sha256 != range.sha256 || seen.initial_caret != seen.caret ||
        seen.initial_character_count != seen.character_count ||
        seen.typing_gap_opened || seen.observed_us == 0)
      return std::nullopt;
    return seen;
  };
  enum class SelectionCheck { Poll, Describe, Paste };
  const auto selection_source_matches =
      [&](SelectionRead &source, SelectionCheck check,
          bool allow_refresh = true, std::uint64_t *observed_us = nullptr,
          std::optional<std::int32_t> paragraph_count = std::nullopt) {
        if (observed_us != nullptr)
          *observed_us = 0;
        const auto reject = [&](const char *stage) {
          const bool context_stage =
              std::string_view{stage} == "selection_source_context_before" ||
              std::string_view{stage} == "selection_source_context_after";
          if (check == SelectionCheck::Describe) {
            outcome.rejection_stage = stage;
            if (!context_stage)
              report_context_failure(stage);
          } else if (check == SelectionCheck::Paste && !context_stage) {
            std::fprintf(stderr, "[punto] selection admission stage=%s\n",
                         stage);
          }
          return false;
        };
        if (!clipboard_time())
          return reject("selection_source_budget");
        if (!context_matches())
          return reject("selection_source_context_before");
        const auto current =
            clipboard_->get_text_with_owner(Selection::Primary, deadline);
        if (!current)
          return reject("selection_source_primary_read");
        const bool refreshed = !same_selection(source, *current);
        if (refreshed &&
            !clipboard_->primary_owner_continuous(source, *current)) {
          prepared_selection_foreign = true;
          return reject("selection_source_primary_identity");
        }
        if (refreshed &&
            (!allow_refresh || request.expected_selection_origin ||
             !initial_editor || current->text != source.text))
          return reject("selection_source_primary_identity");
        if (!context_matches())
          return reject("selection_source_context_before");
        std::uint64_t matched_observed_us = 0;
        if (selection && initial_editor) {
          if (!editor_matches(initial_editor->range, &matched_observed_us))
            return reject("selection_source_range");
          if (paragraph_count) {
            const auto start = initial_editor->selection_start_offset;
            const auto length = initial_editor->range.end - initial_editor->range.start;
            const auto block = paragraph_selection_proof(
                initial_editor->selection_object,
                {start, start + length, initial_editor->range.sha256},
                paragraph_count);
            if (!block)
              return reject("selection_source_paragraph_extent");
            matched_observed_us = std::min(matched_observed_us, block->observed_us);
          }
        } else if (initial_editor && word) {
          // PRIMARY can stay identical when the adjacent character changes.
          const auto range = native_word_range(*current, nullptr,
                                               &matched_observed_us,
                                               paragraph_count);
          if (!range || (require_boundary && !range->at_word_start))
            return reject("selection_source_boundary");
        } else if (initial_editor &&
                   !editor_matches(std::nullopt, &matched_observed_us)) {
          return reject("selection_source_editor");
        }
        if (!lease->valid() ||
            !keyboard_binding.poll_valid(connection, deadline))
          return reject("selection_source_context_after");
        if (refreshed)
          source = *current;
        if (observed_us != nullptr)
          *observed_us = matched_observed_us;
        return true;
      };
  const auto orient_native_selection = [&](const SelectionRead &source,
                                           const AccessibleRange &range,
                                           bool forward,
                                           std::uint64_t *observed_us =
                                               nullptr)
      -> std::optional<SelectionRead> {
    if (observed_us != nullptr)
      *observed_us = 0;
    const auto count = range.end - range.start;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    std::fprintf(
        stderr,
        "[punto-e2e] selection_direction start=%d end=%d forward=%d owner=%u\n",
        range.start, range.end, forward, source.owner);
#endif
    std::uint64_t collapse_observed_us = 0;
    if (!initial_editor || range.start < 0 || count <= 0 ||
        count > static_cast<std::int32_t>(max_paste_chars) ||
        client_of(source.owner) != *active_client || !clipboard_time())
      return std::nullopt;
    if (!clipboard_->selection_identity_matches(Selection::Primary, source,
                                               deadline)) {
      prepared_selection_foreign = true;
      return std::nullopt;
    }
    if (!stroke_map_matches() || !context_matches() ||
        !editor_matches(range, &collapse_observed_us))
      return std::nullopt;
    const auto collapse_admit_until =
        observation_valid_until(collapse_observed_us, deadline);
    if (!collapse_admit_until || !lease->valid() ||
        !keyboard_binding.poll_valid(connection, *collapse_admit_until))
      return std::nullopt;
    // GTK4 can export an empty PRIMARY for a backwards native selection.
    // Reorient only the proven range; this never authorizes a text write.
    bool queued = false;
    const bool collapsed = tap(
        connection, keyboard_binding, forward ? kLeft : kRight, false, deadline,
        false, &queued, nullptr, nullptr, nullptr, *collapse_admit_until);
    if (queued) {
      outcome.status = WordEditStatus::PreparedNotReplayed;
    }
    if (!collapsed)
      return std::nullopt;
    for (std::int32_t i = 0; i < count; ++i) {
      std::uint64_t step_observed_us = 0;
      if (!stroke_map_matches() || !context_matches() ||
          !editor_matches(std::nullopt, &step_observed_us))
        return std::nullopt;
      const auto step_admit_until =
          observation_valid_until(step_observed_us, deadline);
      if (!step_admit_until || !lease->valid() ||
          !keyboard_binding.poll_valid(connection, *step_admit_until))
        return std::nullopt;
      const bool step_accepted = tap(
          connection, keyboard_binding, forward ? kRight : kLeft, true,
          deadline, false, nullptr, nullptr, nullptr, nullptr,
          *step_admit_until);
      if (!step_accepted)
        return std::nullopt;
    }
    const bool exact = stroke_map_matches() && context_matches() &&
                       editor_matches(range, observed_us) && lease->valid() &&
                       keyboard_binding.poll_valid(connection, deadline);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    std::fprintf(stderr, "[punto-e2e] selection_direction completed exact=%d\n",
                 exact);
#endif
    if (!exact)
      return std::nullopt;
    // Collapse may briefly release PRIMARY before the same owner republishes.
    auto oriented = forward
                        ? clipboard_->get_text_with_owner(Selection::Primary,
                                                          deadline)
                        : clipboard_->get_selection_identity(Selection::Primary,
                                                            deadline);
    if (!oriented || !clipboard_->primary_owner_continuous(source, *oriented)) {
      prepared_selection_foreign = true;
      return std::nullopt;
    }
    return oriented;
  };
  struct ReplayTarget {
    std::string object;
    std::int64_t start = -1;
    std::int64_t initial_end = -1;
    std::int64_t unselected_count = -1;
  };
  struct ReplayStrokeBudget {
    Deadline completion{};
    Deadline admit_until{};
  };
  const auto admit_replay_stroke =
      [&](std::uint64_t observed_us,
          Deadline completion_deadline) -> std::optional<ReplayStrokeBudget> {
    const auto valid_until =
        observation_valid_until(observed_us, completion_deadline);
    if (!valid_until || !lease->valid() ||
        !keyboard_binding.poll_valid(connection, *valid_until) ||
        Clock::now() >= *valid_until) {
      return std::nullopt;
    }
    return ReplayStrokeBudget{completion_deadline, *valid_until};
  };
  const auto replay_position_ready =
      [&](const ReplayTarget &target,
          std::size_t replayed_strokes) -> std::optional<ReplayStrokeBudget> {
        if (!initial_editor || !editor_pid || target.object.empty() ||
            target.object == "/" || target.start < 0 ||
            target.unselected_count < target.start || replayed_strokes == 0) {
          return std::nullopt;
        }
        const auto max_caret = static_cast<std::int64_t>(
            std::numeric_limits<std::int32_t>::max());
        if (static_cast<std::uint64_t>(replayed_strokes) >
            static_cast<std::uint64_t>(max_caret - target.start)) {
          return std::nullopt;
        }
        const auto expected_caret =
            target.start + static_cast<std::int64_t>(replayed_strokes);
        const auto expected_count =
            target.unselected_count + static_cast<std::int64_t>(replayed_strokes);
        const auto previous_caret = expected_caret - 1;
        const auto step_deadline =
            std::min(deadline, Clock::now() + kMacroBudget);
        // Replacing the selection can move the caret in a client callback.
        // Confirm the collapse on both sides of the first blocking map read.
        bool first_collapse_seen = false;
        if (replayed_strokes != 1 && !stroke_map_matches(step_deadline)) {
          return std::nullopt;
        }
        for (;;) {
          if (!lease->valid() ||
              !keyboard_binding.poll_valid(connection, step_deadline) ||
              !context_matches() || Clock::now() >= step_deadline) {
            return std::nullopt;
          }
          const auto observed = observe_gui(
              step_deadline, std::nullopt, AccessibleScope::TypingPosition);
          if (!lease->valid()) {
            return std::nullopt;
          }
          if (observed.status == AccessibleStatus::Observed) {
            const bool same_editor =
                observed.bus_epoch == initial_editor->bus_epoch &&
                observed.focus_generation == initial_editor->focus_generation &&
                observed.registry_owner == initial_editor->registry_owner &&
                observed.provider_pid == initial_editor->provider_pid &&
                observed.provider == initial_editor->provider &&
                observed.token == initial_editor->token;
            if (!same_editor || observed.object != target.object) {
              return std::nullopt;
            }
            if (collapsed_typing_observation(observed) &&
                observed.caret == expected_caret) {
              if (observed.character_count != expected_count)
                return std::nullopt;
              if (replayed_strokes == 1 && !first_collapse_seen) {
                first_collapse_seen = true;
                if (!stroke_map_matches(step_deadline))
                  return std::nullopt;
                continue;
              }
              return admit_replay_stroke(
                  observed.observed_us, std::min(step_deadline, deadline));
            }
            if (first_collapse_seen)
              return std::nullopt;
            const bool still_previous_caret =
                collapsed_typing_observation(observed) &&
                observed.caret == previous_caret;
            const bool still_initial_selection =
                replayed_strokes == 1 && !collapsed_editor_range(observed) &&
                target.initial_end > target.start &&
                observed.selection_start == target.start &&
                observed.selection_end == target.initial_end;
            if (!still_previous_caret && !still_initial_selection) {
              return std::nullopt;
            }
          } else if (observed.status != AccessibleStatus::Stale) {
            return std::nullopt;
          }
          if (Clock::now() >= step_deadline ||
              !wait(std::min(step_deadline,
                             Clock::now() + std::chrono::milliseconds{1}))) {
            return std::nullopt;
          }
        }
      };
  enum class PasteRefusal { None, Clean, LayoutPreflight };
  bool long_case_paste = false;
  const auto paste_replacement = [&](SelectionRead *source, bool terminal,
                                     std::size_t erase_count = 0,
                                     PasteRefusal *refusal = nullptr,
                                     std::optional<std::int32_t> selection_count =
                                         std::nullopt) {
    if (refusal != nullptr) {
      *refusal = PasteRefusal::None;
    }
    const auto mark_clean_refusal = [&](bool eligible = true) {
      if (refusal != nullptr) {
        *refusal = eligible ? PasteRefusal::Clean : PasteRefusal::None;
      }
    };
    const bool nested_rich_selection =
        selection && !terminal && initial_editor &&
        !initial_editor->selection_object.empty() &&
        initial_editor->selection_object != initial_editor->object;
    const bool cross_block_rich_selection =
        nested_rich_selection && initial_editor->selection_object == "/";
    const bool verify_word_space = word && !paste_word;
    struct TrimmedSpaceSpec {
      std::string_view object;
      std::int32_t anchor;
      std::int32_t original_count;
      std::int32_t replacement_count;
      std::string_view body;
      Stroke space;
    };
    const auto trimmed_space_spec = [&]() -> std::optional<TrimmedSpaceSpec> {
      const bool inverse_eligible =
          inverse || protected_forward_inverse_eligible(outcome.original,
                                                        outcome.replacement);
      const bool word_candidate =
          word && (!inverse || request.expected_position) && verify_word_space &&
          confirmed_paragraph_extent() && inverse_eligible;
      const bool selection_candidate =
          selection && selection_count && initial_editor &&
          initial_editor->selection_start_offset >= 0 &&
          outcome.original.find_first_of("\r\n\t") == std::string::npos &&
          outcome.replacement.find_first_of("\r\n\t") == std::string::npos &&
          inverse_eligible;
      if ((!word_candidate && !selection_candidate) || erase_count != 0 ||
          terminal || kind != ActiveWindowKind::Gui || held_tab_paste ||
          paste_word || !initial_editor || !editor_pid ||
          !outcome.replacement_position ||
          !ends_with_whitespace(outcome.replacement) ||
          has_unsupported_trailing_whitespace(
              outcome.original, outcome.replacement,
              valid_unrepaired_trimmed_inverse))
        return std::nullopt;
      const std::optional<Stroke> space_stroke =
          replacement && !replacement->empty()
              ? std::optional<Stroke>{replacement->back()}
              : validated_paste_space;
      if (!space_stroke ||
          !is_plain_space_stroke(*space_stroke, outcome.target_layout))
        return std::nullopt;
      const std::string_view body{outcome.replacement.data(),
                                  outcome.replacement.size() - 1};
      const auto body_chars =
          g_utf8_strlen(body.data(), static_cast<gssize>(body.size()));
      const std::string_view target_object =
          selection_candidate
              ? std::string_view{initial_editor->selection_object}
              : std::string_view{initial_editor->object};
      if (target_object.empty() || target_object == "/" ||
          outcome.replacement_position->object != target_object)
        return std::nullopt;
      const auto original_chars =
          static_cast<std::int64_t>(utf8_codepoint_count(outcome.original));
      const auto original_count = selection_candidate
                                      ? *selection_count
                                      : initial_editor->character_count;
      std::int64_t anchor = -1;
      if (selection_candidate) {
        anchor = static_cast<std::int64_t>(
            initial_editor->selection_start_offset);
      } else {
        const auto end =
            std::max(initial_editor->caret, initial_editor->selection_end);
        anchor = static_cast<std::int64_t>(end) - original_chars;
      }
      const auto new_count = original_count - original_chars + body_chars + 1;
      if (anchor < 0 || anchor + original_chars > original_count ||
          new_count > std::numeric_limits<std::int32_t>::max() ||
          outcome.replacement_position->caret != anchor + body_chars + 1)
        return std::nullopt;
      return TrimmedSpaceSpec{target_object, static_cast<std::int32_t>(anchor),
                              original_count, static_cast<std::int32_t>(new_count),
                              body, *space_stroke};
    };
    const auto trimmed_spec = trimmed_space_spec();
    const auto source_paragraph_count =
        trimmed_spec ? std::optional{trimmed_spec->original_count} : std::nullopt;
    const bool trailing_whitespace =
        ends_with_whitespace(outcome.original) ||
        ends_with_whitespace(outcome.replacement);
    const bool unsupported_tail =
        trailing_whitespace && has_unsupported_trailing_whitespace(
                                   outcome.original, outcome.replacement,
                                   valid_unrepaired_trimmed_inverse);
    if (!terminal && !held_tab_paste && trailing_whitespace &&
        (cross_block_rich_selection ||
         (unsupported_tail && (paragraph_word || nested_rich_selection)) ||
         (!unsupported_tail && (verify_word_space || selection_count) &&
          (!trimmed_spec || keyboard_binding.xinput_opcode() == 0)))) {
      outcome.rejection_stage = "trimmed_space_unrepairable";
      return;
    }
    // A missing flat-field proof must never send a long case edit back
    // through the per-key replay that can expire mid-replacement.
    if (long_case_paste || (!terminal && !held_tab_paste && unsupported_tail)) {
      outcome.rejection_stage = long_case_paste ? "case_paste_source"
                                               : "trimmed_space_unrepairable";
      if (!initial_editor ||
          (unsupported_tail && !ends_with_whitespace(outcome.original)))
        return;
      const auto end = selection ? initial_editor->range.end
                                 : std::max(initial_editor->caret,
                                            initial_editor->selection_end);
      if (!plain_selection_matches(outcome.original, end))
        return;
    }
    if (terminal) {
      outcome.rejection_stage = "terminal_paste_keymap";
      if (!resolve_locked_levels(
              connection, initial_state->locked_mods, keyboard->num_lock_mask,
              keyboard->xkb_map_identity, {}, {}, deadline, true)) {
        return;
      }
    }
    // This transport owns snapshot admission, including unrepresentable text.
    if (!snapshot_clipboard()) {
      mark_clean_refusal();
      return;
    }
    outcome.rejection_stage = "selection_confirmation";
    if (source) {
      const auto current =
          clipboard_->get_text_with_owner(Selection::Primary, deadline);
      if (!current || !same_selection(*source, *current)) {
        return;
      }
    }
    const auto primary_still_matches = [&] {
      if (!source) {
        return true;
      }
      const auto check_deadline =
          std::min(hard_deadline, Clock::now() + kClipboardBudget);
      return clipboard_ && clipboard_->is_open() &&
             Clock::now() < check_deadline &&
             clipboard_->selection_identity_matches(
                 Selection::Primary, *source, check_deadline);
    };
    bool source_pinned = false;
    const auto source_matches = [&](Deadline *admit_until = nullptr,
                                    bool *expired = nullptr) {
      if (admit_until != nullptr) {
        *admit_until = {};
      }
      if (expired != nullptr) {
        *expired = false;
      }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      std::fprintf(stderr, "[punto-e2e] paste_source_validation stage=%.*s\n",
                   static_cast<int>(outcome.rejection_stage.size()),
                   outcome.rejection_stage.data());
#endif
      if (!source && erase_count != 0) {
        return terminal_child_matches(admit_until);
      }
      const auto proof_started = Clock::now();
      std::uint64_t observed_us = 0;
      const bool matched =
          source
              ? selection_source_matches(*source, SelectionCheck::Paste,
                                         !source_pinned, &observed_us,
                                         source_paragraph_count)
              : (context_matches() &&
                 editor_matches(std::nullopt, &observed_us) &&
                 lease->valid() &&
                 keyboard_binding.poll_valid(connection, deadline));
      if (!matched) {
        return false;
      }
      Deadline child_admit_until{};
      if (terminal &&
          !terminal_child_matches(
              admit_until != nullptr ? &child_admit_until : nullptr, expired)) {
        return false;
      }
      if (admit_until != nullptr) {
        auto valid_until =
            initial_editor
                ? observation_valid_until(observed_us, deadline,
                                          kSelectionClientSettle, expired)
                : bounded_admit_until(proof_started, deadline,
                                      kSelectionClientSettle, expired);
        if (!valid_until) {
          return false;
        }
        if (terminal) {
          if (child_admit_until == Deadline{} ||
              Clock::now() >= child_admit_until) {
            if (expired != nullptr) {
              *expired = true;
            }
            return false;
          }
          *valid_until = std::min(*valid_until, child_admit_until);
        }
        *admit_until = *valid_until;
      }
      return true;
    };
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (source && word && !inverse && kind == ActiveWindowKind::Gui &&
        outcome.status == WordEditStatus::PreparedNotReplayed) {
      (void)punto_e2e_layout_cleanup_phase(4);
    }
#endif
    if (!source_matches()) {
      return;
    }
    bool terminal_mutated = false;
    ScopeExit terminal_layout_rollback{[&] {
      if (!terminal || erase_count == 0 || terminal_mutated ||
          outcome.status != WordEditStatus::Rejected ||
          group == initial_state->group || !terminal_origin ||
          !lease->valid() || !connection.is_open()) {
        return;
      }
      const auto saved_stage = outcome.rejection_stage;
      const auto saved_transition = outcome.layout_transition;
      if (begin_phase_budget(kDesktopLayoutCleanupBudget, hard_deadline) &&
          context_matches() &&
          application_pid(connection, *initial_focus, deadline) ==
              terminal_origin->provider_pid &&
          (!clipboard_ || !clipboard_->is_open() ||
           clipboard_->active_client_id(deadline) == active_client) &&
          terminal_child_matches() &&
          ensure_layout(initial_state->group, true)) {
        outcome.layout_transition = DesktopLayoutTransitionState::NotRequested;
      } else {
        outcome.layout_transition = saved_transition;
      }
      outcome.rejection_stage = saved_stage;
    }};
    outcome.rejection_stage = "paste_layout_preflight";
    if (!finish_layout()) {
      if (refusal != nullptr) {
        *refusal = PasteRefusal::LayoutPreflight;
      }
      return;
    }
    if (!renew_budget(kMacroBudget)) {
      mark_clean_refusal();
      return;
    }
    outcome.rejection_stage = "paste_source_before_publication";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_before_paste_publication();
#endif
    if (!source_matches()) {
      return;
    }
    const auto replacement_payload =
        clipboard_->text_payload(outcome.replacement);
    // Context validation can pump pending pastes. Keep preparation private
    // until a submitted publication needs restoration.
    auto prepared = std::make_unique<PendingPaste>();
    prepared->previous = *previous_clipboard;
    prepared->retirement_deadline = Clock::now() + kPendingPasteNoReceiptBudget +
                                    kPendingPasteReceiptMaxBudget;
    const bool protected_publication =
        long_case_paste || trimmed_spec.has_value() ||
        request.expected_selection_origin.has_value();
    const InputIdleFunction admit_raw_input = [&](Deadline limit) {
      return keyboard_binding.poll_valid(connection, limit);
    };
    const InputIdleFunction admit_idle_input = [&](Deadline limit) {
      return (!input_idle_ || input_idle_(limit)) && admit_raw_input(limit);
    };
    outcome.rejection_stage = "clipboard_ownership";
    prepared->publication = clipboard_->set_payload_if_owner(
        Selection::Clipboard, prepared->previous.origin, replacement_payload,
        deadline, !inverse, source,
        protected_publication ? &admit_idle_input : &admit_raw_input, true);
    if (!prepared->publication.submitted &&
        prepared->publication.retryable_prewrite_timeout) {
      source_pinned = true;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      punto_e2e_before_paste_retry();
#endif
      const auto retry_clipboard_valid = [&] {
        return (!input_idle_ || input_idle_(deadline)) && lease &&
               lease->valid() && clipboard_session_ == lease->generation() &&
               clipboard_ && clipboard_->is_open() && !pending_;
      };
      const auto current_clipboard =
          retry_clipboard_valid() && clipboard_time()
              ? clipboard_->get_selection_identity(Selection::Clipboard,
                                                   deadline)
              : std::nullopt;
      outcome.rejection_stage = "paste_retry_context";
      if (!retry_clipboard_valid() || !current_clipboard ||
          !same_selection_identity(prepared->previous.origin,
                                   *current_clipboard) ||
          !clipboard_time() || hotkey_keys() != HotkeyKeysResult::Clear ||
          !(erase_count != 0 ? terminal_matches() : source_matches()) ||
          !retry_clipboard_valid() || !clipboard_time()) {
        return;
      }
      outcome.rejection_stage = "clipboard_ownership";
      prepared->publication = clipboard_->set_payload_if_owner(
          Selection::Clipboard, prepared->previous.origin, replacement_payload,
          deadline, false, source, &admit_idle_input, true);
    }
    if (!prepared->publication.submitted) {
      mark_clean_refusal();
      return;
    }
    pending_ = std::move(prepared);
    published_paste_generation = pending_->publication.generation;
    pending_->generation = pending_->publication.generation;
    pending_->uncertain_restore = !pending_->publication.completed;
    if (erase_count != 0) {
      outcome.retry_policy = WordEditRetryPolicy::Never;
    }
    if (!pending_->publication.completed) {
      outcome.rejection_stage = "clipboard_publication_uncertain";
      return;
    }
    if (erase_count == 0) {
      outcome.status = WordEditStatus::PreparedNotReplayed;
    }
    const auto generation = pending_->generation;
    const auto owns_pending = [&](bool allow_macro_deadline = false) {
      const auto ownership_deadline =
          allow_macro_deadline
              ? deadline
              : std::min(deadline, Clock::now() + kClipboardBudget);
      return clipboard_ && pending_ && pending_->generation == generation &&
             clipboard_->owns_generation(Selection::Clipboard, generation,
                                         ownership_deadline);
    };
    outcome.rejection_stage = "paste_receipt_arm";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_before_paste_receipt_arm();
#endif
    if (!owns_pending(true)) {
      mark_clean_refusal();
      return;
    }
    const auto receipt = clipboard_->arm_paste_receipt(
        Selection::Clipboard, *active_client, generation, deadline, source);
    if (!receipt) {
      mark_clean_refusal(primary_still_matches());
      return;
    }
    source_pinned = true;
    bool paste_queued = false;
    ScopeExit unsent_receipt{[&] {
      if (!paste_queued && clipboard_) {
        clipboard_->cancel_paste_receipt(*receipt);
      }
    }};
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_after_paste_receipt_arm();
#endif
    outcome.rejection_stage = "paste_context_before_dispatch";
    if (!owns_pending()) {
      mark_clean_refusal();
      return;
    }
    const bool context_ready =
        erase_count == 0 && source
            ? clipboard_time() && context_matches() &&
                  clipboard_->selection_identity_matches(Selection::Primary,
                                                         *source, deadline) &&
                  (!terminal || terminal_child_matches())
            : source_matches();
    if (!context_ready) {
      return;
    }
    const auto pending_generation_matches = [&] {
      return clipboard_ && pending_ && pending_->generation == generation &&
             clipboard_->locally_owns_generation(Selection::Clipboard,
                                                 generation);
    };
    const auto erase_receipt_matches = [&] {
      return pending_generation_matches() &&
             clipboard_->check_pending_paste(*receipt, deadline);
    };
    xcb_client_message_event_t dispatch_marker{};
    Deadline dispatch_at{};
    const auto activate_receipt = [&](Deadline limit) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      if (erase_count != 0)
        punto_e2e_before_terminal_activation();
#endif
      dispatch_at = Clock::now();
      return clipboard_ && clipboard_->activate_paste_receipt(
                 *receipt, dispatch_at + kPendingPasteNoReceiptBudget,
                 std::min(deadline, limit), &dispatch_marker) &&
             dispatch_marker.window != XCB_WINDOW_NONE;
    };
    gint last_terminal_caret = -1;
    const auto terminal_remainder_observed = [&](std::size_t erased, bool allow_lag)
        -> std::optional<std::uint64_t> {
      if (!terminal_origin)
        return std::nullopt;
      const auto caret = terminal_origin->caret - static_cast<gint>(erased);
      const auto start = terminal_origin->caret - static_cast<gint>(erase_count);
      const auto last_caret = last_terminal_caret < 0 ? terminal_origin->caret
                                                     : last_terminal_caret;
      if (start <= 0 || caret > last_caret)
        return std::nullopt;
      const std::string_view original = request.expected;
      const auto upper = allow_lag ? last_caret : caret;
      AccessibleRange range{start, caret, {}};
      range.sha256.reserve(static_cast<std::size_t>(upper - caret + 1) * 64);
      auto *end = g_utf8_offset_to_pointer(original.data(), caret - start);
      for (auto observed_caret = caret;; ++observed_caret) {
        range.sha256 += terminal_digest(original.substr(
            0, static_cast<std::size_t>(end - original.data())));
        if (observed_caret == upper)
          break;
        end = g_utf8_next_char(end);
      }
      const auto verified = observe_terminal_suffix(range);
      if (!verified || verified->caret < caret || verified->caret > upper)
        return std::nullopt;
      last_terminal_caret = verified->caret;
      return verified->observed_us;
    };
    bool terminal_proof_refreshed = false;
    const auto admit_remaining_terminal = [&](std::size_t erased) {
      const bool paste = erased == erase_count;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      if (!paste)
        punto_e2e_before_terminal_erase_proof(erased);
#endif
      const auto observed_us = terminal_remainder_observed(erased, erased != 0 && !paste);
      if (!observed_us) {
        if (erased == 0)
          outcome.rejection_stage = "terminal_echo_changed";
        return false;
      }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      if (!paste)
        punto_e2e_terminal_proof(erased, false);
#endif
      bool expired = false;
      const auto valid_until = observation_valid_until(
          *observed_us, deadline, kSelectionClientSettle, &expired);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      if (paste && valid_until)
        punto_e2e_terminal_proof(erased, true);
#endif
      if (!lease->valid() || (!paste && !erase_receipt_matches()) ||
          (erased == 0 && input_idle_ && !input_idle_(deadline)))
        return false;
      bool activation_failed = false;
      const auto admit_step = [&](Deadline limit) {
        if (paste && dispatch_marker.window == XCB_WINDOW_NONE) {
          if (!keyboard_binding.poll_valid(connection, limit))
            return false;
          if (Clock::now() >= limit || !lease->valid())
            return false;
          // This prepares the receipt marker locally. The tap still needs
          // a current proof before sending the marker to the X server.
          if (!activate_receipt(deadline)) {
            activation_failed = true;
            return false;
          }
        }
        return lease->valid() && keyboard_binding.admit_tap(connection, limit);
      };
      if (valid_until && Clock::now() < *valid_until && admit_step(*valid_until))
        return true;
      const auto receipt_matches = [&] {
        if (dispatch_marker.window == XCB_WINDOW_NONE)
          return erase_receipt_matches();
        // An already activated receipt keeps its marker across the read.
        return pending_generation_matches() &&
               clipboard_->paste_receipt_status(*receipt) ==
                   PasteReceiptStatus::Pending;
      };
      if (activation_failed ||
          (!expired && (!valid_until || Clock::now() < *valid_until)) ||
          terminal_proof_refreshed || Clock::now() >= deadline ||
          (input_idle_ && !input_idle_(deadline)) ||
          !keyboard_binding.admit_tap(connection, deadline) ||
          !stroke_map_matches() || !owns_pending() || !receipt_matches())
        return false;

      terminal_proof_refreshed = true;
      const auto refreshed_us = terminal_remainder_observed(erased, false);
      if (!refreshed_us)
        return false;
      const auto fresh_until =
          observation_valid_until(*refreshed_us, deadline);
      return fresh_until && stroke_map_matches() && owns_pending() &&
             receipt_matches() && (!input_idle_ || input_idle_(deadline)) &&
             admit_step(*fresh_until);
    };
    if (erase_count != 0) {
      // Admit the UTF-8 transfer before the first destructive key. Paste does
      // not encode replacement characters through the client's input method.
      if (erase_count != utf8_codepoint_count(request.expected) ||
          !begin_phase_budget(kTotalMacroBudget,
                              hard_deadline - kDesktopLayoutCleanupBudget)) {
        return;
      }
      outcome.rejection_stage = "terminal_erase";
      for (std::size_t i = 0; i < erase_count; ++i) {
        if (!stroke_map_matches() || !owns_pending()) {
          return;
        }
        const InputIdleFunction admit_erase = [&](Deadline) {
          return admit_remaining_terminal(i);
        };
        outcome.retry_policy = WordEditRetryPolicy::Never;
        bool erase_queued = false;
        const bool accepted = tap(connection, keyboard_binding, kBackspace,
                                  false, deadline, false, &erase_queued,
                                  nullptr, nullptr, nullptr, Deadline::max(),
                                  false, &admit_erase);
        if (erase_queued) {
          terminal_mutated = true;
          outcome.status = WordEditStatus::PartialFailure;
        }
        if (!accepted) {
          return;
        }
      }
      if (!begin_phase_budget(kMacroBudget, hard_deadline)) {
        return;
      }
    }
    outcome.rejection_stage = "paste_submission";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_before_paste_chord();
#endif
    if (!stroke_map_matches()) {
      if (erase_count == 0) {
        mark_clean_refusal(primary_still_matches());
      }
      return;
    }
    if (!owns_pending()) {
      mark_clean_refusal();
      return;
    }
    auto paste_admit_until = Deadline::max();
    if (erase_count == 0) {
      bool paste_source_expired = false;
      if (!source_matches(&paste_admit_until, &paste_source_expired) ||
          paste_admit_until == Deadline{}) {
        if (paste_source_expired) {
          mark_clean_refusal(primary_still_matches());
        }
        return;
      }
      if (input_idle_ && !input_idle_(paste_admit_until)) {
        mark_clean_refusal();
        return;
      }
      const auto paste_guard_valid = [&] {
        return lease->valid() &&
               keyboard_binding.poll_valid(connection, paste_admit_until) &&
               Clock::now() < paste_admit_until;
      };
      if (!paste_guard_valid() || !activate_receipt(paste_admit_until)) {
        mark_clean_refusal(primary_still_matches());
        return;
      }
      if (input_idle_ && !input_idle_(paste_admit_until)) {
        mark_clean_refusal();
        return;
      }
      if (!paste_guard_valid()) {
        mark_clean_refusal(primary_still_matches());
        return;
      }
    }
    // VTE's Ctrl+Shift+Insert requests CLIPBOARD without a layout-dependent
    // letter accelerator. Shift+Insert alone would request PRIMARY instead.
    const InputIdleFunction admit_paste = [&](Deadline) {
      return admit_remaining_terminal(erase_count);
    };
    const bool paste_accepted = tap(
        connection, keyboard_binding, terminal ? kTerminalPaste : kPaste,
        terminal, deadline, true, &paste_queued, nullptr,
        nullptr, &dispatch_marker, paste_admit_until, false,
        erase_count != 0 ? &admit_paste : nullptr);
    if (!paste_queued) {
      mark_clean_refusal();
      return;
    }
    terminal_mutated = true;
    retire_retained_context();
    outcome.status = WordEditStatus::PartialFailure;
    if (pending_ && pending_->generation == generation) {
      pending_->receipt = *receipt;
      pending_->retirement_deadline =
          dispatch_at + kPendingPasteNoReceiptBudget +
          kPendingPasteReceiptMaxBudget;
      pending_->edit_block_deadline =
          Clock::now() + kPendingPasteEditBlockBudget;
    }
    if (!paste_accepted) {
      return;
    }
    while (pending_ && pending_->waiting_for_delivery() && clipboard_time() &&
           wait(Clock::now() + std::chrono::milliseconds{1})) {
      (void)keyboard_binding.poll_valid(connection, deadline);
      pump();
    }
    if (!clipboard_ ||
        !(erase_count != 0 ? clipboard_->paste_delivered(*receipt)
                           : clipboard_->paste_receipt_seen(*receipt))) {
      return;
    }
    const auto delivered_at = Clock::now();
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    const auto fixture_pause =
        std::chrono::nanoseconds{punto_e2e_after_paste_delivered(
            [](void *owner) { static_cast<WordEditor *>(owner)->pump(); },
            this)};
    deadline += fixture_pause;
    hard_deadline += fixture_pause;
#endif
    const auto drop_unproven_paste_position = [&] {
      outcome.replacement_position.reset();
      outcome.replacement_keys.clear();
      outcome.allow_native_undo_fallback = false;
      outcome.unverified_paste_extent = true;
      outcome.status = WordEditStatus::Dispatched;
    };
    const auto report_trimmed_space_repair =
        [&](AccessibleStatus status, const char *reason) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      std::fprintf(stderr,
                   "[punto-e2e] trimmed_space_repair status=%u sent=%d reason=%s\n",
                   static_cast<unsigned>(status),
                   static_cast<int>(outcome.repaired_trimmed_space), reason);
#else
      (void)status;
      (void)reason;
#endif
    };
    // Counted terminal edits already set the layout before erasing. Verify it
    // during the client's settle interval, keeping the receipt grace separate.
    if (!finish_layout() ||
        !settle_layout_client(erase_count != 0 ? delivered_at : Clock::now()) ||
        !context_matches()) {
      if (trimmed_spec) {
        if (keyboard_binding.intervening_input_rejected())
          report_trimmed_space_repair(AccessibleStatus::Unavailable,
                                      "raw_key_history");
        drop_unproven_paste_position();
      }
      return;
    }
    if (trimmed_spec) {
      const auto &spec = *trimmed_spec;
      const auto repair_deadline = std::min(deadline, hard_deadline);
      const auto full_end =
          static_cast<std::int32_t>(outcome.replacement_position->caret);
      const auto post_paste = observe_gui(
          repair_deadline, std::nullopt, AccessibleScope::TypingPosition);
      const bool short_by_one = post_paste.caret == full_end - 1 &&
                                post_paste.character_count == spec.replacement_count - 1;
      const bool full_extent = post_paste.caret == full_end &&
                               post_paste.character_count == spec.replacement_count;
      if (!same_accessible_editor(post_paste, spec.object)) {
        drop_unproven_paste_position();
        return;
      }
      if (!collapsed_typing_observation(post_paste) ||
          (!short_by_one && !full_extent)) {
        report_trimmed_space_repair(AccessibleStatus::Stale, "confirm_failed");
        drop_unproven_paste_position();
        return;
      }
      if (short_by_one &&
          (!stroke_map_matches(repair_deadline) ||
           clipboard_->active_client_id(repair_deadline) != active_client ||
           !context_matches(true))) {
        drop_unproven_paste_position();
        return;
      }
      const auto proof_is_current = [&](Deadline until) {
        return lease->valid() && !cancelled && Clock::now() < until &&
               observe_transition_raw_keys(true, {}, false) ==
                   RawKeyHistoryResult::Clear &&
               Clock::now() < until;
      };
      const std::string_view pasted_text =
          short_by_one ? spec.body : std::string_view{outcome.replacement};
      AccessibleObservation confirmed_body;
      const bool body_matches = confirm_text_before_caret(
          spec.object, post_paste, spec.anchor, pasted_text, repair_deadline,
          confirmed_body);
      const auto body_valid_until =
          observation_valid_until(confirmed_body.observed_us, repair_deadline);
      const bool body_proven = body_matches && body_valid_until &&
                               proof_is_current(*body_valid_until);
      if (full_extent && !body_proven) {
        drop_unproven_paste_position();
        return;
      }
      if (short_by_one) {
        const auto trimmed_input_idle = [&] {
          if (!can_complete_space_)
            return !input_idle_ || input_idle_(repair_deadline);
          const PrintableKeys empty_printable{};
          return can_complete_space_(
              printable_keys_by_group && group >= 0 && group <= 1
                  ? (*printable_keys_by_group)[static_cast<std::size_t>(group)]
                  : empty_printable);
        };
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
        verify_paste_raw_key_matcher_once();
#endif
        bool space_queued = false;
        const char *repair_reason = body_proven ? "submit_guard" : "confirm_failed";
        if (body_proven && is_plain_space_stroke(spec.space, group) &&
            hotkey_keys() == HotkeyKeysResult::Clear && trimmed_input_idle() &&
            proof_is_current(*body_valid_until)) {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
          punto_e2e_before_repair_tap();
#endif
          outcome.repaired_trimmed_space =
              proof_is_current(*body_valid_until) &&
              tap(connection, keyboard_binding, kSpace, false, repair_deadline,
                  false, &space_queued, nullptr, nullptr, nullptr,
                  *body_valid_until) &&
              observe_transition_raw_keys(true, {}, false) ==
                  RawKeyHistoryResult::Clear;
          repair_reason = outcome.repaired_trimmed_space ? "sent" : "tap_failed";
        }
        if (!outcome.repaired_trimmed_space) {
          if (!space_queued && body_proven && proof_is_current(*body_valid_until)) {
            outcome.replacement.assign(spec.body.data(), spec.body.size());
            outcome.trimmed_space_unrepaired = true;
            outcome.replacement_position->caret = post_paste.caret;
            if (!outcome.replacement_keys.empty() &&
                outcome.replacement_keys.back().code == KEY_SPACE) {
              outcome.replacement_keys.pop_back();
            }
          } else {
            drop_unproven_paste_position();
          }
        }
        report_trimmed_space_repair(
            confirmed_body.status, keyboard_binding.intervening_input_rejected()
                                       ? "raw_key_history" : repair_reason);
        if (!outcome.replacement_position)
          return;
      }
    } else if (erase_count == 0 && !editor_matches()) {
      return;
    }
    if (erase_count != 0) {
      // The receipt already proved delivery. After its quiet period a failed
      // pre-submit restore is independent of the PTY edit and its undo.
      if (!begin_phase_budget(kTotalMacroBudget, hard_deadline)) {
        return;
      }
      if (pending_ && pending_->generation == generation) {
        pending_->restore_admitted = true;
      }
      const auto restoring = [&] {
        return pending_ && pending_->generation == generation &&
               !pending_->restore_only_at;
      };
      while (restoring() && Clock::now() < deadline) {
        pump();
        if (restoring() && !wait(Clock::now() + std::chrono::milliseconds{1})) {
          return;
        }
      }
      // Delivery was confirmed above. The remaining authority for undo is
      // the original terminal pane, independent of clipboard recovery.
      if (restoring() || !terminal_child_matches()) {
        return;
      }
    }
    outcome.status = WordEditStatus::Dispatched;
    if (source) {
      retain_completed_selection(*source);
    }
  };
  if (native_undo) {
    const auto restore_native_undo_layout = [&] {
      if (group == initial_state->group)
        return;
      const auto saved_stage = outcome.rejection_stage;
      if (begin_phase_budget(kLayoutTransitionBudget,
                             hard_deadline - kDesktopLayoutCleanupBudget)) {
        (void)ensure_layout(initial_state->group);
      }
      outcome.rejection_stage = saved_stage;
    };
    if (!ensure_layout(0))
      return outcome;
    if (!renew_budget(kMacroBudget) || !stroke_map_matches()) {
      restore_native_undo_layout();
      return outcome;
    }
    std::uint64_t undo_observed_us = 0;
    if (!context_matches() ||
        !editor_matches(std::nullopt, &undo_observed_us)) {
      outcome.rejection_stage = "inverse_editor_changed";
      restore_native_undo_layout();
      return outcome;
    }
    const auto undo_admit_until =
        observation_valid_until(undo_observed_us, deadline);
    if (!undo_admit_until || !lease->valid() ||
        !keyboard_binding.poll_valid(connection, *undo_admit_until)) {
      outcome.rejection_stage = "inverse_editor_changed";
      restore_native_undo_layout();
      return outcome;
    }
    bool undo_queued = false;
    const bool undo_accepted =
        tap(connection, keyboard_binding, kUndo, false, deadline, true,
            &undo_queued, nullptr, nullptr, nullptr, *undo_admit_until);
    if (!undo_queued) {
      restore_native_undo_layout();
      return outcome;
    }
    outcome.status = WordEditStatus::PartialFailure;
    if (undo_accepted && finish_layout()) {
      outcome.status = WordEditStatus::Dispatched;
    }
    return outcome;
  }

  if (selection) {
    if (!begin_phase_budget(kTotalMacroBudget,
                            hard_deadline - kDesktopLayoutCleanupBudget)) {
      return outcome;
    }
    if (request.require_full_selection &&
        (!initial_editor || initial_editor->range.start != 0 ||
         initial_editor->range.end <= 0 ||
         initial_editor->selection_object != initial_editor->object ||
         initial_editor->range.identity != accessible_flat_selection_identity(
             initial_editor->provider, initial_editor->object, 0,
             initial_editor->range.end, initial_editor->range.end,
             initial_editor->range.sha256))) {
      outcome.rejection_stage = "selection_source_full_range";
      return outcome;
    }
    auto selection_origin_pin = request.expected_selection_origin;
    const auto selection_origin_changed = [&] {
      if (!selection_origin_pin)
        return false;
      const auto current = selection_origin(deadline);
      if (!current || *current == *selection_origin_pin)
        return false;
      outcome.rejection_stage = "selection_origin";
      return true;
    };
    outcome.rejection_stage = "selection_source";
    if (selection_origin_changed())
      return outcome;
    auto source = clipboard_->get_text_with_owner(Selection::Primary, deadline);
    if (selection_origin_pin &&
        (!source || source->identity() != *selection_origin_pin)) {
      outcome.rejection_stage = "selection_origin";
      return outcome;
    }
    if (source && source->text.empty() && initial_editor) {
      outcome.rejection_stage = "selection_direction";
      source = orient_native_selection(*source, initial_editor->range, true);
    }
    if (!source || source->text.empty() || source->text.size() > 4096 ||
        client_of(source->owner) != *active_client || !context_matches()) {
      return outcome;
    }
    if (initial_editor) {
      gchar *hash = g_compute_checksum_for_data(
          G_CHECKSUM_SHA256,
          reinterpret_cast<const guchar *>(source->text.data()),
          source->text.size());
      const bool exact =
          initial_editor->range.end - initial_editor->range.start ==
              g_utf8_strlen(source->text.data(),
                            static_cast<gssize>(source->text.size())) &&
          initial_editor->range.sha256 == hash;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      std::fprintf(stderr,
                   "[punto-e2e] selection_source_proof start=%d end=%d "
                   "chars=%ld bytes=%zu hash_match=%d exact=%d\n",
                   initial_editor->range.start, initial_editor->range.end,
                   g_utf8_strlen(source->text.data(),
                                 static_cast<gssize>(source->text.size())),
                   source->text.size(), initial_editor->range.sha256 == hash,
                   exact);
#endif
      g_free(hash);
      if (!exact || !editor_matches(initial_editor->range)) {
        outcome.rejection_stage = "selection_source_range";
        return outcome;
      }
    }
    if (selection_origin_pin)
      selection_origin_pin = source->identity();
    const bool terminal = kind == ActiveWindowKind::Terminal;
    if (terminal && !terminal_text(source->text)) {
      outcome.rejection_stage = "terminal_source_text";
      return outcome;
    }
    outcome.rejection_stage = "selection_transform";
    switch (request.operation) {
    case WordEditOperation::SelectionLayout: {
      const int from =
          source_group(source->text, request.source_layout, *keyboard);
      const auto converted =
          transform_layout(connection, *keyboard, source->text, from,
                           initial_state->locked_mods, deadline);
      if (!converted)
        return outcome;
      outcome.replacement = *converted;
      outcome.target_layout = 1 - from;
    } break;
    case WordEditOperation::SelectionCase:
      outcome.replacement = invert_case(source->text);
      break;
    case WordEditOperation::SelectionTranslit:
      outcome.replacement = transliterate(source->text);
      break;
    default:
      return outcome;
    }
    if (outcome.replacement.empty() || outcome.replacement == source->text ||
        outcome.replacement.size() > 4096 ||
        (terminal && !terminal_text(outcome.replacement))) {
      return outcome;
    }
    outcome.original = terminal ? std::string{} : source->text;
    outcome.terminal_insert = terminal;
    outcome.replacement_position.reset();
    if (initial_editor && !terminal &&
        !initial_editor->selection_object.empty() &&
        initial_editor->selection_object != "/" &&
        initial_editor->selection_start_offset >= 0 &&
        g_utf8_validate(outcome.replacement.data(),
                        static_cast<gssize>(outcome.replacement.size()),
                        nullptr) &&
        outcome.original.find_first_of("\r\n") == std::string::npos &&
        outcome.replacement.find_first_of("\r\n") == std::string::npos) {
      const auto replacement_chars = utf8_codepoint_count(outcome.replacement);
      const auto start =
          static_cast<std::int64_t>(initial_editor->selection_start_offset);
      const auto max_caret =
          static_cast<std::int64_t>(std::numeric_limits<std::int32_t>::max());
      if (replacement_chars > 0 &&
          static_cast<std::uint64_t>(replacement_chars) <=
              static_cast<std::uint64_t>(max_caret - start)) {
        outcome.replacement_position = WordEditPosition{
            initial_editor->selection_object,
            start + static_cast<std::int64_t>(replacement_chars)};
      }
    }
    const auto stable_selection_receipt = [&](SelectionRead expected) {
      std::optional<SelectionRead> stable_selection;
      std::optional<Deadline> stable_since;
      while (clipboard_->is_open() &&
             Clock::now() + std::chrono::milliseconds{30} < deadline &&
             context_matches()) {
        (void)clipboard_->pump_events();
        if (selection_origin_changed())
          break;
        auto observed =
            clipboard_->get_text_with_owner(Selection::Primary, deadline);
        if (selection_origin_pin && observed &&
            observed->identity() != *selection_origin_pin) {
          outcome.rejection_stage = "selection_origin";
          break;
        }
        if (observed && !same_selection(expected, *observed) &&
            selection_source_matches(expected, SelectionCheck::Poll)) {
          observed = expected;
        }
        if (prepared_selection_foreign)
          break;
        const bool authorized = observed && same_selection(expected, *observed);
        if (!authorized) {
          stable_selection.reset();
          stable_since.reset();
        } else if (!stable_selection ||
                   !same_selection(*stable_selection, *observed)) {
          stable_selection = std::move(observed);
          stable_since = Clock::now();
        } else if (stable_since &&
                   (Clock::now() - *stable_since >= kSelectionClientSettle ||
                    (initial_editor &&
                     editor_matches(initial_editor->range)))) {
          return stable_selection;
        }
        if (!wait(Clock::now() + std::chrono::milliseconds{1})) {
          break;
        }
      }
      return std::optional<SelectionRead>{};
    };
    auto direct_replay =
        !terminal && outcome.replacement.find('\t') == std::string::npos
            ? plan_text(outcome.replacement, keyboard->alphabet,
                        static_cast<std::uint8_t>(outcome.target_layout))
            : std::optional<std::vector<Stroke>>{};
    std::vector<Stroke> no_expected;
    if (direct_replay &&
        !resolve_locked_levels(connection, initial_state->locked_mods,
                               keyboard->num_lock_mask,
                               keyboard->xkb_map_identity, no_expected,
                               *direct_replay, deadline)) {
      direct_replay.reset();
    }
    if (direct_replay &&
        request.operation == WordEditOperation::SelectionCase &&
        std::ranges::any_of(*direct_replay, [&](const Stroke &stroke) {
          return stroke.group != group;
        })) {
      // Case-only edits remain independent of a desktop layout transition.
      direct_replay.reset();
    }
    long_case_paste =
        direct_replay && chromium_editor && initial_editor &&
        request.operation == WordEditOperation::SelectionCase &&
        std::ssize(*direct_replay) > kBrowserReplayStrokeLimit &&
        outcome.replacement_position &&
        initial_editor->selection_object == initial_editor->object &&
        protected_forward_inverse_eligible(outcome.original,
                                           outcome.replacement);
    if (direct_replay && !long_case_paste) {
      outcome.rejection_stage = "selection_confirmation";
      auto confirmed = stable_selection_receipt(*source);
      if (!confirmed || !context_matches()) {
        return outcome;
      }
      // Each awaited hop shares this original replay deadline.
      const auto replay_limit = hard_deadline - kDesktopLayoutCleanupBudget -
                                kExtendedLayoutClientSettle;
      if (!begin_phase_budget(kTotalMacroBudget, replay_limit)) {
        return outcome;
      }
      std::optional<ReplayTarget> replay_target;
      if (initial_editor && !terminal &&
          !initial_editor->selection_object.empty() &&
          initial_editor->selection_object != "/") {
        const auto start =
            static_cast<std::int64_t>(initial_editor->selection_start_offset);
        const auto extent =
            initial_editor->range.end - initial_editor->range.start;
        const auto end = start + extent;
        if (start < 0 || extent <= 0 ||
            end > std::numeric_limits<std::int32_t>::max()) {
          return outcome;
        }
        const auto proof = paragraph_selection_proof(
            initial_editor->selection_object,
            {static_cast<std::int32_t>(start), static_cast<std::int32_t>(end),
             initial_editor->range.sha256});
        if (!proof)
          return outcome;
        replay_target = ReplayTarget{proof->object, start, end,
                                     proof->character_count - extent};
      }
      outcome.rejection_stage = "selection_replay";
      bool replayed = true;
      bool replacement_started = false;
      std::size_t replayed_strokes = 0;
      for (const auto &stroke : *direct_replay) {
        if (stroke.group != group &&
            (!ensure_layout(stroke.group) ||
             !begin_phase_budget(kTotalMacroBudget, replay_limit))) {
          replayed = false;
          break;
        }
        ReplayStrokeBudget stroke_budget{deadline, {}};
        if (replay_target && replacement_started) {
          const auto ready =
              replay_position_ready(*replay_target, replayed_strokes);
          if (!ready) {
            replayed = false;
            break;
          }
          stroke_budget = *ready;
        } else {
          std::uint64_t step_observed_us = 0;
          if ((replacement_started && !stroke_map_matches()) ||
              !context_matches() ||
              !editor_matches(std::nullopt, &step_observed_us)) {
            replayed = false;
            break;
          }
          if (replacement_started) {
            const auto valid_until = observation_valid_until(
                step_observed_us, stroke_budget.completion);
            if (!valid_until || !lease->valid() ||
                !keyboard_binding.poll_valid(connection, *valid_until)) {
              replayed = false;
              break;
            }
            stroke_budget.admit_until = *valid_until;
          }
        }
        if (!replacement_started) {
          std::uint64_t observed_us = 0;
          if (!stroke_map_matches() ||
              !selection_source_matches(*confirmed, SelectionCheck::Describe,
                                        true, &observed_us)) {
            replayed = false;
            break;
          }
          if (replay_target) {
            const auto ready =
                admit_replay_stroke(observed_us, stroke_budget.completion);
            if (!ready) {
              replayed = false;
              break;
            }
            stroke_budget = *ready;
          } else {
            const auto valid_until = observation_valid_until(
                observed_us, stroke_budget.completion);
            if (!valid_until || !lease->valid() ||
                !keyboard_binding.poll_valid(connection, *valid_until)) {
              replayed = false;
              break;
            }
            stroke_budget.admit_until = *valid_until;
          }
        }
        bool stroke_queued = false;
        const bool accepted =
            tap(connection, keyboard_binding, stroke.key, stroke.shifted,
                stroke_budget.completion, false, &stroke_queued, nullptr,
                nullptr, nullptr, stroke_budget.admit_until, true);
        if (stroke_queued) {
          replacement_started = true;
          outcome.status = WordEditStatus::PartialFailure;
        }
        if (!accepted) {
          replayed = false;
          break;
        }
        ++replayed_strokes;
      }
      if (replayed && (!settle_layout_client() || !stable_context_matches())) {
        replayed = false;
      }
      if (replayed && replay_target &&
          !replay_position_ready(*replay_target, replayed_strokes)) {
        replayed = false;
      }
      if (!replayed) {
        if (!replacement_started && keyboard_binding.intervening_input_rejected())
          outcome.rejection_stage = "selection_source_input";
        if (replacement_started) {
          outcome.replacement_position.reset();
          outcome.allow_native_undo_fallback = false;
        }
        return outcome;
      }
      outcome.rejection_stage = "selection_layout_finalize";
      if (!ensure_layout(outcome.target_layout)) {
        return outcome;
      }
      outcome.status = WordEditStatus::Dispatched;
      retain_completed_selection(*confirmed);
      return outcome;
    }
    // Paste delivery has a separate clipboard-transfer lifetime. A held
    // Tab never enters this path, and direct replay does not touch CLIPBOARD.
    std::optional<std::int32_t> selection_paragraph_count;
    // Inline and nested editors can trim the same clipboard text. An
    // identical object path says nothing about preservation of that space.
    const bool verify_selection_space =
        !terminal && single_trailing_space_pair(outcome.original, outcome.replacement) &&
        !has_unsupported_trailing_whitespace(outcome.original, outcome.replacement);
    if (verify_selection_space) {
      if (outcome.original.find_first_of("\r\n") != std::string::npos ||
          outcome.replacement.find_first_of("\r\n") != std::string::npos ||
          !initial_editor || !editor_pid || !outcome.replacement_position ||
          outcome.replacement_position->object !=
              initial_editor->selection_object) {
        outcome.rejection_stage = "trimmed_space_unrepairable";
        return outcome;
      }
      std::vector<Stroke> space_replacement;
      if (const auto space_stroke =
              prepare_space_stroke(outcome.target_layout)) {
        space_replacement.push_back(*space_stroke);
      }
      std::array<PrintableKeys, 2> resolved_printable{};
      if (space_replacement.size() != 1 ||
          !resolve_locked_levels(
              connection, initial_state->locked_mods, keyboard->num_lock_mask,
              keyboard->xkb_map_identity, no_expected, space_replacement,
              deadline, false, Translation::None, {}, false,
              &resolved_printable, &keyboard->modifier_masks) ||
          !is_plain_space_stroke(space_replacement.front(),
                                 outcome.target_layout)) {
        outcome.rejection_stage = "trimmed_space_unrepairable";
        return outcome;
      }
      printable_keys_by_group = resolved_printable;
      validated_paste_space = space_replacement.front();
      outcome.rejection_stage = "selection_confirmation";
    }
    auto confirmed = stable_selection_receipt(*source);
    if (confirmed && verify_selection_space) {
      const auto orig_chars = utf8_codepoint_count(outcome.original);
      const auto start =
          static_cast<std::int64_t>(initial_editor->selection_start_offset);
      const auto max_caret =
          static_cast<std::int64_t>(std::numeric_limits<std::int32_t>::max());
      if (orig_chars == 0 ||
          static_cast<std::uint64_t>(orig_chars) >
              static_cast<std::uint64_t>(max_caret - start)) {
        outcome.rejection_stage = "trimmed_space_unrepairable";
        return outcome;
      }
      const auto expected_end = static_cast<std::int32_t>(
          start + static_cast<std::int64_t>(orig_chars));
      const auto block_obs = paragraph_selection_proof(
          initial_editor->selection_object,
          {static_cast<std::int32_t>(start), expected_end,
           initial_editor->range.sha256});
      if (!block_obs) {
        outcome.rejection_stage = "trimmed_space_unrepairable";
        return outcome;
      }
      selection_paragraph_count = block_obs->character_count;
    }
    if (confirmed) {
      paste_replacement(&*confirmed, terminal, 0, nullptr,
                        selection_paragraph_count);
      if (outcome.status == WordEditStatus::Dispatched && long_case_paste)
        outcome.layout_word_pasted = true;
      if (!terminal && outcome.status == WordEditStatus::Dispatched &&
          !outcome.repaired_trimmed_space &&
          !outcome.trimmed_space_unrepaired && !outcome.unverified_paste_extent) {
        outcome.single_paste_selection = true;
      }
    }
    return outcome;
  }

  outcome.original = request.expected;
  outcome.replacement =
      outcome.terminal_history ? terminal_replacement : request.replacement;
  if (!renew_budget(kMacroBudget)) {
    return outcome;
  }
  const bool terminal = kind == ActiveWindowKind::Terminal;
  // A terminal replacement is destructive from its first Backspace and has no
  // selection receipt that can protect an exact GUI range. Keep the desktop
  // transition as a preflight there. GUI editors select first and revalidate
  // that exact receipt after their desktop transition.
  if (terminal) {
    // Check the visible echo first. A delayed one may settle only inside the
    // original window, still bound to the same terminal token.
    const auto original_settle = started + kSelectionClientSettle;
    bool stale_echo = false;
    if (!terminal_matches(&stale_echo) &&
        !(stale_echo && Clock::now() < original_settle &&
          wait(original_settle) && terminal_matches())) {
      outcome.rejection_stage = "terminal_echo_unverified";
      return outcome;
    }
    paste_replacement(nullptr, true, expected->size());
    return outcome;
  }
  outcome.rejection_stage = "selection_prepare";
  outcome.retry_policy = WordEditRetryPolicy::Never;
  xcb_window_t prepared_owner = XCB_WINDOW_NONE;
  std::unique_ptr<RetainedWordSelection> prepared_receipt;
  std::unique_ptr<SelectionRead> confirmed_selection;
  const auto capture_prepared_receipt = [&] {
    prepared_receipt = std::make_unique<RetainedWordSelection>(
        RetainedWordSelection{*confirmed_selection, *initial_focus,
                              lease->generation(), request.text_input_sequence,
                              false, outcome.editor_token, editor_child});
  };
  const auto cleanup_failed_layout_preflight = [&] {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    std::fprintf(stderr, "[punto-e2e] layout_first_rejection stage=%.*s\n",
                 static_cast<int>(outcome.rejection_stage.size()),
                 outcome.rejection_stage.data());
#endif
    // Failed cleanup must not orphan our confirmed temporary selection.
    // Retain lineage only; fresh input still needs a new proven range.
    ScopeExit failed_preparation_lineage{[&] {
      if (prepared_receipt && !preparation_lineage_revoked &&
          !focus_return_pending) {
        prepared_receipt->requires_fresh_text_input = true;
        if (revoked_word_context_ &&
            revoked_word_context_->focus_window == *initial_focus &&
            revoked_word_context_->session_generation == lease->generation() &&
            revoked_word_context_->editor_child == editor_child &&
            revoked_word_context_->text_input_sequence ==
                request.text_input_sequence) {
          revoked_word_context_.reset();
        }
        retained_word_selection_ = std::move(prepared_receipt);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
        punto_e2e_cleanup_receipt_retained();
#endif
      }
    }};
    // A protocol error closes the transaction connection.  The XI2 interval
    // across a replacement connection is unknowable, so do not collapse the
    // selection.  Keep only its exact ClipboardManager identity as lineage;
    // it cannot authorize replay of the old request.
    if (post_bridge_keymap_connection_lost && prepared_receipt) {
      validate_transition_raw_keys = false;
      return;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    const auto fixture_pause =
        std::chrono::nanoseconds{punto_e2e_layout_cleanup_phase(0)};
    hard_deadline += fixture_pause;
    deadline += fixture_pause;
#endif
    const auto cleanup_started = Clock::now();
    if (cleanup_started >= hard_deadline) {
      return;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_delay_layout_cleanup();
#endif
    deadline = std::min(hard_deadline,
                        cleanup_started + kDesktopLayoutCleanupBudget);
    if (cleanup_and_retain(prepared_receipt, true, deadline) &&
        !preparation_lineage_revoked && !focus_return_pending) {
      if (outcome.layout_transition !=
          DesktopLayoutTransitionState::TargetObserved) {
        outcome.retry_policy = WordEditRetryPolicy::AfterFreshInput;
      }
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    (void)punto_e2e_layout_cleanup_phase(2);
#endif
    validate_transition_raw_keys = false;
  };
  const auto cleanup_failed_paste_layout_preflight = [&](PasteRefusal refusal) {
    if (refusal != PasteRefusal::LayoutPreflight || !word || inverse ||
        kind != ActiveWindowKind::Gui ||
        outcome.status != WordEditStatus::PreparedNotReplayed) {
      return false;
    }
    if (!prepared_receipt)
      capture_prepared_receipt();
    validate_transition_raw_keys =
        observe_gui_word_transition &&
        outcome.target_layout != initial_state->group;
    cleanup_failed_layout_preflight();
    return true;
  };
  std::unique_ptr<SelectionRead> prepared_selection;
  Deadline prepared_selection_since{};
  bool prepared_selection_stable = false;
  bool current_word_extending = false;
  bool prepared_selection_forward = false;
  std::optional<AccessibleRange> pending_word_step;
  std::optional<AccessibleRange> prepared_word_range;
  std::uint64_t prepared_word_observed_us = 0;
  std::optional<std::int32_t> proven_word_start;
  {
    if (!primary_selection_baseline) {
      (void)clipboard_->pump_events();
      primary_selection_baseline =
          clipboard_->get_selection_identity(Selection::Primary, deadline);
      if (!primary_selection_baseline) {
        outcome.rejection_stage = "selection_prepare_primary_baseline";
        return outcome;
      }
    }
  }
  const std::size_t expected_extent =
      paste_only_inverse ? utf8_codepoint_count(request.expected)
                         : (expected ? expected->size() : std::size_t{0});
  const auto prepared_owner_continuous = [&](const SelectionRead &current) {
    const auto &before = prepared_selection ? *prepared_selection
                                            : *primary_selection_baseline;
    // Before the editor first publishes PRIMARY, both samples can be NONE.
    if ((!prepared_selection && (before.owner == XCB_WINDOW_NONE ||
                                 before.owner != current.owner)) ||
        clipboard_->primary_owner_continuous(before, current))
      return true;
    prepared_selection_foreign = true;
    return false;
  };
  const auto observe_prepared_selection = [&](const SelectionRead &current,
                                              bool allow_stale_lineage) {
    if (prepared_selection_foreign || !prepared_owner_continuous(current)) {
      return;
    }
    const auto current_extent = utf8_codepoint_count(current.text);
    const bool bounded_extent =
        client_of(current.owner) == *active_client && current_extent > 0 &&
        (current_word ? current.text.size() <= 4096
                      : current_extent <= expected_extent);
    if (!bounded_extent) {
      if (prepared_selection) {
        prepared_selection_foreign = true;
      }
      return;
    }
    if (!prepared_selection) {
      if ((primary_selection_baseline->owner != XCB_WINDOW_NONE &&
           same_selection_identity(*primary_selection_baseline, current)) ||
          (!current_word && !allow_stale_lineage &&
           !request.expected.ends_with(current.text))) {
        return;
      }
      prepared_selection = std::make_unique<SelectionRead>(current);
      prepared_selection_since = Clock::now();
    } else if (same_selection(*prepared_selection, current)) {
      prepared_selection_stable =
          Clock::now() - prepared_selection_since >= kSelectionClientSettle;
      return;
    } else if (current_word_extending && pending_word_step &&
               !same_selection_identity(*prepared_selection, current) &&
               current_extent ==
                   static_cast<std::size_t>(pending_word_step->end -
                                            pending_word_step->start) &&
               (current.text.ends_with(prepared_selection->text) ||
                prepared_selection->text.ends_with(current.text))) {
      std::optional<AccessibleRange> observed;
      std::uint64_t range_observed_us = 0;
      const auto range =
          native_word_range(current, &observed, &range_observed_us);
      if (!range || range->start != pending_word_step->start ||
          range->end != pending_word_step->end || !context_matches()) {
        if (observed) {
          const auto previous_start =
              pending_word_step->end -
              static_cast<std::int32_t>(
                  utf8_codepoint_count(prepared_selection->text));
          gchar *hash = g_compute_checksum_for_data(
              G_CHECKSUM_SHA256,
              reinterpret_cast<const guchar *>(prepared_selection->text.data()),
              prepared_selection->text.size());
          prepared_selection_foreign =
              observed->start != previous_start ||
              observed->end != pending_word_step->end ||
              observed->sha256 != hash;
          g_free(hash);
        }
        return;
      }
      prepared_selection = std::make_unique<SelectionRead>(current);
      prepared_selection_since = Clock::now();
      prepared_selection_stable = false;
      current_word_extending = false;
      pending_word_step.reset();
      prepared_word_range = range;
      prepared_word_observed_us = range_observed_us;
    } else if (!current_word && !prepared_selection_stable &&
               current_extent >
                   utf8_codepoint_count(prepared_selection->text) &&
               current.text.ends_with(prepared_selection->text)) {
      prepared_selection = std::make_unique<SelectionRead>(current);
      prepared_selection_since = Clock::now();
      prepared_selection_stable = false;
      current_word_extending = false;
    } else if (current.text == prepared_selection->text) {
      // A client may republish the same proven range after its first reply.
      prepared_word_observed_us = 0;
      prepared_word_range =
          native_word_range(current, nullptr, &prepared_word_observed_us);
      if (!prepared_word_range || !context_matches()) {
        prepared_selection_foreign = true;
        return;
      }
      prepared_selection = std::make_unique<SelectionRead>(current);
      prepared_selection_since = Clock::now();
      prepared_selection_stable = false;
    } else {
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      std::fprintf(
          stderr,
          "[punto-e2e] selection_lineage_changed same_owner=%d same_text=%d "
          "old_stamp=%u new_stamp=%u old_gen=%llu new_gen=%llu\n",
          current.owner == prepared_selection->owner,
          current.text == prepared_selection->text,
          prepared_selection->selection_timestamp, current.selection_timestamp,
          static_cast<unsigned long long>(prepared_selection->owner_generation),
          static_cast<unsigned long long>(current.owner_generation));
#endif
      prepared_selection_foreign = true;
      return;
    }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    if (current_word || current_extent == expected_extent) {
      deadline = Deadline{
          std::chrono::nanoseconds{punto_e2e_selection_observed_deadline(
              std::chrono::duration_cast<std::chrono::nanoseconds>(
                  deadline.time_since_epoch())
                  .count())}};
    }
#endif
  };
  const auto cleanup_prepared_selection = [&](bool allow_stale_lineage) {
    if (keyboard_binding.intervening_input_rejected()) {
      invalidate_retained_context();
      return false;
    }
    const auto cleanup_started = Clock::now();
    if (cleanup_started >= hard_deadline) {
      return false;
    }
    deadline =
        std::min(hard_deadline, cleanup_started + kSelectionCleanupBudget);
    while (!prepared_selection_foreign &&
           (!prepared_selection ||
            (!prepared_selection_stable &&
             (current_word || prepared_selection->text != request.expected))) &&
           clipboard_->is_open() &&
           Clock::now() + kClipboardBudget < deadline) {
      (void)clipboard_->pump_events();
      const auto observed =
          clipboard_->get_text_with_owner(Selection::Primary, deadline);
      if (observed) {
        observe_prepared_selection(*observed, allow_stale_lineage);
      }
      if (!wait(Clock::now() + std::chrono::milliseconds{1})) {
        break;
      }
    }
    if (prepared_selection_foreign) {
      invalidate_retained_context();
      return false;
    }
    if (!prepared_selection ||
        (!prepared_selection_stable &&
         (current_word || prepared_selection->text != request.expected))) {
      if (!initial_editor || request.expected.empty() || !stroke_map_matches())
        return false;
      auto observed = observe_gui(deadline);
      gchar *hash = g_compute_checksum_for_data(
          G_CHECKSUM_SHA256,
          reinterpret_cast<const guchar *>(request.expected.data()),
          request.expected.size());
      const bool exact =
          observed.status == AccessibleStatus::Observed &&
          observed.range.end == initial_editor->caret &&
          observed.range.end - observed.range.start ==
              g_utf8_strlen(request.expected.data(),
                            static_cast<gssize>(request.expected.size())) &&
          observed.range.sha256 == hash && observed.range.start >= 0;
      g_free(hash);
      std::uint64_t range_observed_us = 0;
      if (!exact || !cleanup_context_matches() ||
          !editor_matches(observed.range, &range_observed_us))
        return false;
      const auto cleanup_admit_until =
          observation_valid_until(range_observed_us, deadline);
      if (!cleanup_admit_until || !lease->valid() ||
          !keyboard_binding.poll_valid(connection, *cleanup_admit_until))
        return false;
      // PRIMARY's reader may have closed, but this independent continuous child
      // and exact range still authorize only selection collapse, never replay.
      return tap(connection, keyboard_binding, kRight, false, deadline, false,
                 nullptr, nullptr, nullptr, nullptr, *cleanup_admit_until);
    }
    if (!connection.is_open()) {
      if (!lease->valid()) {
        return false;
      }
      connection = lease->open_bounded_connection(deadline);
      if (!connection.is_open()) {
        return false;
      }
      auto cleanup_xkb = reply<xcb_xkb_use_extension_reply_t>(
          connection, xcb_xkb_use_extension(connection.get(), 1, 0).sequence,
          deadline);
      const auto saved_stage = outcome.rejection_stage;
      if (!cleanup_xkb || !cleanup_xkb->supported ||
          !keyboard_binding.subscribe(connection, deadline) ||
          !keyboard_binding.subscribe_focus(connection, *initial_focus,
                                            deadline) ||
          !prepare_xtest() || !prepare_xinput()) {
        return false;
      }
      outcome.rejection_stage = saved_stage;
    }
    auto receipt = std::make_unique<RetainedWordSelection>(
        RetainedWordSelection{*prepared_selection, *initial_focus,
                              lease->generation(), request.text_input_sequence,
                              false, outcome.editor_token, editor_child});
    return cleanup_and_retain(receipt, false, deadline);
  };
  bool selection_write_queued = false;
  if (!begin_phase_budget(kTotalMacroBudget,
                          hard_deadline - kDesktopLayoutCleanupBudget)) {
    return outcome;
  }
  const auto log_selection_refusal = [&](const char *phase,
                                         std::size_t stroke) {
    const auto now = Clock::now();
    std::fprintf(
        stderr,
        "[punto] Selection preparation refused phase=%s stroke=%zu "
        "context_failure=%u prepared=%d cancelled=%d connection_open=%d "
        "elapsed_us=%lld remaining_us=%lld\n",
        phase, stroke, static_cast<unsigned>(stable_context_failure),
        selection_write_queued, cancelled, connection.is_open(),
        static_cast<long long>(
            std::chrono::duration_cast<std::chrono::microseconds>(now - started)
                .count()),
        static_cast<long long>(
            std::chrono::duration_cast<std::chrono::microseconds>(deadline -
                                                                  now)
                .count()));
  };
  const auto selection_strokes =
      current_word ? std::size_t{1} : expected_extent;
  bool manual_caret_advanced = false;
  const bool tracked_readiness =
      (request.operation == WordEditOperation::Word || tracked_manual) &&
      initial_editor &&
      initial_editor->selection_start == initial_editor->selection_end;
  if (tracked_readiness) {
    // A renderer can publish an entire burst of typing at once. Before any
    // selection, both caret samples must lie in the same proposed span.
    outcome.rejection_stage =
        current_word ? "current_word_caret_not_ready" : "auto_caret_not_ready";
    const auto settle = started + kSelectionClientSettle;
    // Count the quiet interval already observed by EventLoop only when the
    // editor has published the full typed span and its trailing space. This
    // proof can shorten the wait, never authorize the selection or a key.
    const auto &first = *initial_editor;
    AccessibleObservation rendered;
    const bool settled =
        allow_trailing_space_gap && request.last_text_input_at != Deadline{} &&
        started - request.last_text_input_at >= kSelectionClientSettle &&
        first.caret >= tracked_span_count && first.initial_caret == first.caret &&
        first.initial_character_count == first.character_count &&
        !first.typing_gap_opened && Clock::now() < settle &&
        confirm_text_before_caret(
            first.object, first,
            static_cast<std::int32_t>(first.caret - tracked_span_count),
            request.expected, std::min(settle, deadline), rendered);
    if (!settled && Clock::now() < settle && !wait(settle))
      return outcome;
  }
  // Check context and child identity (detecting paragraph_word) before the
  // settled Range admission so one Range proof authorizes stroke 0 whenever no
  // later blocking setup runs.
  outcome.rejection_stage = "selection_prepare";
  if (!context_matches() || !editor_matches()) {
    log_selection_refusal("context", 0);
    if (inverse) {
      return reject_stale_inverse();
    }
    return outcome;
  }
  // Long selections need a paste even when every character is a normal
  // cursor step. Native undo can split the replacement into delete and insert.
  if (paste_only_inverse && !case_paste_inverse &&
      expected_extent <= kMaxCharacters && !paragraph_word &&
      request.single_paste_selection &&
      !single_trailing_space_pair(request.expected, request.replacement) &&
      !plain_suffix_inverse) {
    outcome.rejection_stage = "text_plan";
    if (lease->valid() && can_fallback_unrepresentable_native_undo()) {
      outcome.allow_native_undo_fallback = true;
    }
    return outcome;
  }
  if (paste_only_inverse && !plain_suffix_inverse) {
    if (has_unsupported_trailing_whitespace(
            request.expected, request.replacement,
            valid_unrepaired_trimmed_inverse) ||
        ((ends_with_whitespace(request.expected) ||
          ends_with_whitespace(request.replacement)) &&
         (!validated_paste_space || !confirmed_paragraph_extent()))) {
      outcome.rejection_stage = "trimmed_space_unrepairable";
      if (lease->valid() && request.single_paste_selection &&
          can_fallback_unrepresentable_native_undo()) {
        outcome.allow_native_undo_fallback = true;
      }
      return outcome;
    }
  }
  const auto same_editor_identity = [&](const AccessibleObservation &ready) {
    return ready.status == AccessibleStatus::Observed && lease->valid() &&
           ready.bus_epoch == initial_editor->bus_epoch &&
           ready.focus_generation == initial_editor->focus_generation &&
           ready.registry_owner == initial_editor->registry_owner &&
           ready.provider_pid == initial_editor->provider_pid &&
           ready.provider == initial_editor->provider &&
           ready.token == initial_editor->token &&
           ready.object == initial_editor->object && ready.range.start >= 0;
  };
  bool first_stroke_position_authorized = false;
  if (tracked_readiness) {
    if (!late_xinput) {
      if (!stroke_map_matches()) {
        log_selection_refusal("tap", 0);
        return outcome;
      }
      if (!lease->valid() || !context_matches()) {
        log_selection_refusal("context", 0);
        return outcome;
      }
    }
    outcome.rejection_stage =
        current_word ? "current_word_caret_not_ready" : "auto_caret_not_ready";
    const auto typed = tracked_span_count;
    auto ready = observe_gui(
        deadline, std::nullopt, AccessibleScope::TypingPosition);
    TypingTrajectory trajectory;
    const bool hops_valid =
        typed > 0 && collapsed_typing_observation(*initial_editor) &&
        collapsed_typing_observation(ready) &&
        trajectory.apply_summary(initial_editor->initial_caret,
                                 initial_editor->initial_character_count,
                                 initial_editor->caret,
                                 initial_editor->character_count,
                                 initial_editor->typing_gap_opened,
                                 allow_trailing_space_gap) &&
        trajectory.step(initial_editor->caret, initial_editor->character_count,
                        ready.initial_caret, ready.initial_character_count,
                        true, allow_trailing_space_gap,
                        allow_trailing_space_gap) &&
        trajectory.apply_summary(ready.initial_caret,
                                 ready.initial_character_count, ready.caret,
                                 ready.character_count,
                                 ready.typing_gap_opened,
                                 allow_trailing_space_gap) &&
        !trajectory.gap_open();
    const std::int64_t total_caret_delta =
        static_cast<std::int64_t>(ready.caret) - initial_editor->initial_caret;
    if (!same_editor_identity(ready) || !hops_valid ||
        (!current_word && static_cast<std::int64_t>(ready.caret) < typed) ||
        total_caret_delta < 0 || total_caret_delta > typed)
      return outcome;
    manual_caret_advanced =
        current_word && ready.caret != initial_editor->initial_caret;
    initial_editor = std::move(ready);
    first_stroke_position_authorized = true;
    outcome.rejection_stage = "selection_prepare";
  }
  // Some editors capitalize a paragraph's first word as Space is inserted.
  // Permit only that single change to a fully tracked layout conversion.
  std::string capitalized_source;
  if (request.operation == WordEditOperation::Word && initial_editor &&
      request.target_layout != request.source_layout &&
      initial_editor->selection_start == initial_editor->selection_end &&
      initial_editor->caret == static_cast<std::int32_t>(selection_strokes) &&
      request.expected.ends_with(' ') && request.replacement.ends_with(' ') &&
      selection_strokes > 1 &&
      request.source_keys.size() == selection_strokes &&
      outcome.replacement_keys.size() == selection_strokes &&
      count_letters(request.expected).second == selection_strokes - 1 &&
      count_letters(request.replacement).second == selection_strokes - 1 &&
      g_unichar_islower(g_utf8_get_char(request.expected.data())) &&
      g_unichar_islower(g_utf8_get_char(request.replacement.data()))) {
    const auto &first = expected->front().text;
    capitalized_source =
        invert_case(first) + request.expected.substr(first.size());
  }
  if (late_xinput) {
    if (!prepare_xinput()) {
      if (inverse && request.protected_space_inverse() &&
          previous_context_admitted && previous_selection &&
          !selection_write_queued &&
          outcome.status == WordEditStatus::Rejected && lease->valid() &&
          clipboard_ && clipboard_->is_open() && clipboard_time() &&
          clipboard_->selection_identity_matches(
              Selection::Primary, previous_selection->selection, deadline)) {
        preserve_previous_context();
      }
      if (inverse && !request.protected_space_inverse() && lease->valid() &&
          (!paste_only_inverse
               ? (valid_expected_position(request.expected_position) &&
                  !request.expected_editor_token.empty())
               : can_fallback_unrepresentable_native_undo())) {
        outcome.allow_native_undo_fallback = true;
      }
      return outcome;
    }
    outcome.rejection_stage = "selection_prepare";
    first_stroke_position_authorized = false;
  }
  bool confirmed_interior_paragraph = false;
  bool direct_replay_interior_paragraph = false;
  std::uint64_t first_stroke_observed_us =
      initial_editor ? initial_editor->observed_us : 0;
  if (initial_editor) {
    if (!first_stroke_position_authorized) {
      if (!collapsed_editor_range(*initial_editor) &&
          (!retained_active_selection_admitted || !primary_selection_baseline ||
           !clipboard_time() ||
           !clipboard_->selection_identity_matches(
               Selection::Primary, *primary_selection_baseline, deadline))) {
        log_selection_refusal("context", 0);
        if (inverse) {
          return reject_stale_inverse();
        }
        return outcome;
      }
      if (!stroke_map_matches()) {
        log_selection_refusal("tap", 0);
        return outcome;
      }
      if (!lease->valid() || !context_matches()) {
        log_selection_refusal("context", 0);
        if (inverse) {
          return reject_stale_inverse();
        }
        return outcome;
      }
      // Authorize the first GUI stroke at the settled position regardless of
      // when the input extensions were initialized.
      const bool observe_count =
          track_typing_position || paste_only_inverse ||
          valid_unrepaired_trimmed_inverse ||
          ((paragraph_word || current_word || renderer_layout || case_paste_inverse) &&
           collapsed_editor_range(*initial_editor));
      const auto ready = observe_gui(
          deadline, std::nullopt,
          observe_count ? AccessibleScope::TypingPosition
                        : AccessibleScope::Range);
      if (!same_editor_identity(ready) ||
          ready.caret != initial_editor->caret ||
          ready.selection_start != initial_editor->selection_start ||
          ready.selection_end != initial_editor->selection_end ||
          ready.range.start != initial_editor->range.start ||
          ready.range.end != initial_editor->range.end ||
          ready.range.sha256 != initial_editor->range.sha256 ||
          ready.range.identity != initial_editor->range.identity ||
          (observe_count &&
           ((initial_editor->character_count >= 0 &&
             ready.character_count != initial_editor->character_count) ||
            ready.character_count < 0 ||
            ready.caret > ready.character_count ||
            ready.initial_caret != ready.caret ||
            ready.initial_character_count != ready.character_count ||
            ready.typing_gap_opened))) {
        log_selection_refusal("context", 0);
        if (inverse) {
          return reject_stale_inverse();
        }
        return outcome;
      }
      first_stroke_observed_us = ready.observed_us;
      if (observe_count) {
        initial_editor->character_count = ready.character_count;
      }
    }
    confirmed_interior_paragraph =
        initial_editor->character_count >= 0 &&
        std::max(initial_editor->caret, initial_editor->selection_end) <
            initial_editor->character_count;
    direct_replay_interior_paragraph =
        paragraph_word && !paste_only_inverse && !paste_word &&
        !held_tab_paste && !current_word && !request.single_paste_selection &&
        !request.protected_space_inverse() && expected && !expected->empty() &&
        replacement && !replacement->empty() &&
        !initial_editor->object.empty() && initial_editor->object != "/" &&
        !request.expected_editor_token.empty() &&
        (!inverse || valid_expected_position(request.expected_position)) &&
        confirmed_interior_paragraph &&
        single_trailing_space_pair(request.expected, request.replacement) &&
        !has_unsupported_trailing_whitespace(request.expected,
                                             request.replacement) &&
        is_plain_space_stroke(expected->back(), expected->back().group) &&
        is_plain_space_stroke(replacement->back(), replacement->back().group);
    if (!current_word && paragraph_word && !held_tab_paste &&
        !direct_replay_interior_paragraph &&
        (ends_with_whitespace(request.expected) ||
         ends_with_whitespace(request.replacement)) &&
        (paste_word || !confirmed_paragraph_extent() ||
         keyboard_binding.xinput_opcode() == 0 ||
         (!inverse && !protected_forward_inverse_eligible(
                          request.expected, request.replacement)) ||
         has_unsupported_trailing_whitespace(
             request.expected, request.replacement,
             valid_unrepaired_trimmed_inverse) ||
         !(replacement && !replacement->empty()
               ? is_plain_space_stroke(replacement->back(),
                                       outcome.target_layout)
               : (validated_paste_space &&
                  is_plain_space_stroke(*validated_paste_space,
                                        outcome.target_layout))))) {
      outcome.rejection_stage = "trimmed_space_unrepairable";
      if (inverse && lease->valid() && request.single_paste_selection &&
          can_fallback_unrepresentable_native_undo()) {
        outcome.allow_native_undo_fallback = true;
      }
      return outcome;
    }
    if (!lease->valid() ||
        !keyboard_binding.poll_valid(connection, deadline)) {
      log_selection_refusal("context", 0);
      if (inverse) {
        return reject_stale_inverse();
      }
      return outcome;
    }
  }
  retire_retained_context();
  for (std::size_t i = 0; i < selection_strokes; ++i) {
    std::uint64_t stroke_observed_us = first_stroke_observed_us;
    if (i > 0 && (!stroke_map_matches() || !context_matches() ||
                  !editor_matches(std::nullopt, &stroke_observed_us))) {
      log_selection_refusal("context", i);
      if (selection_write_queued) {
        (void)cleanup_prepared_selection(false);
      }
      return outcome;
    }
    const auto stroke_admit_until =
        observation_valid_until(stroke_observed_us, deadline);
    if (!stroke_admit_until || !lease->valid() ||
        !keyboard_binding.poll_valid(connection, *stroke_admit_until)) {
      log_selection_refusal("context", i);
      if (selection_write_queued) {
        (void)cleanup_prepared_selection(false);
      }
      return outcome;
    }
    bool stroke_queued = false;
    const bool accepted = tap(connection, keyboard_binding, kLeft, true,
                              deadline, current_word, &stroke_queued, nullptr,
                              nullptr, nullptr, *stroke_admit_until);
    if (stroke_queued) {
      outcome.status = WordEditStatus::PreparedNotReplayed;
      selection_write_queued = true;
    }
    if (!accepted) {
      log_selection_refusal("tap", i);
      if (selection_write_queued) {
        (void)cleanup_prepared_selection(false);
      }
      return outcome;
    }
  }
  {
    std::size_t boundary_steps = 0;
    for (;;) {
      outcome.rejection_stage = "selection_confirmation";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      deadline = Deadline{
          std::chrono::nanoseconds{punto_e2e_selection_confirmation_deadline(
              std::chrono::duration_cast<std::chrono::nanoseconds>(
                  deadline.time_since_epoch())
                  .count())}};
#endif
      const auto confirmation_limit =
          hard_deadline - (current_word
                               ? 2 * kMacroBudget + kDesktopLayoutCleanupBudget
                               : kSelectionCleanupBudget);
      if (!begin_phase_budget(kMacroBudget, confirmation_limit)) {
        (void)cleanup_prepared_selection(true);
        return outcome;
      }
      bool selection_confirmed = false;
      std::size_t confirmation_reads = 0;
      std::size_t confirmation_read_failures = 0;
      std::size_t confirmation_expected_reads = 0;
      bool tried_forward_selection = false;
      while (!prepared_selection_foreign && clipboard_->is_open() &&
             Clock::now() + std::chrono::milliseconds{30} < deadline &&
             context_matches()) {
        // A native proof belongs only to this PRIMARY sample, never a retry.
        prepared_word_range.reset();
        prepared_word_observed_us = 0;
        (void)clipboard_->pump_events();
        auto observed =
            clipboard_->get_text_with_owner(Selection::Primary, deadline);
        if (observed && observed->text.empty() && !tried_forward_selection &&
            initial_editor) {
          if (!prepared_owner_continuous(*observed))
            break;
          const auto selected = observe_gui(deadline);
          if (selected.status == AccessibleStatus::Observed &&
              selected.range.start >= 0 &&
              selected.range.end > selected.range.start &&
              selected.range.end == initial_editor->caret &&
              client_of(observed->owner) == *active_client) {
            tried_forward_selection = true;
            if (!begin_phase_budget(kTotalMacroBudget, confirmation_limit))
              break;
            observed = orient_native_selection(*observed, selected.range, true);
            if (!observed ||
                !begin_phase_budget(kMacroBudget, confirmation_limit))
              break;
            prepared_selection_forward = true;
          }
        }
        if (observed) {
          ++confirmation_reads;
          SelectionRead current = std::move(observed).value();
          if (client_of(current.owner) == *active_client) {
            observe_prepared_selection(current, true);
            if (!prepared_selection_foreign && !current_word_extending &&
                prepared_selection &&
                same_selection(*prepared_selection, current) &&
                (current_word || current.text == request.expected ||
                 (!capitalized_source.empty() &&
                  current.text == capitalized_source))) {
              ++confirmation_expected_reads;
              if (!confirmed_selection ||
                  !same_selection(*confirmed_selection, current)) {
                confirmed_selection =
                    std::make_unique<SelectionRead>(std::move(current));
                if (current_word && prepared_word_range) {
                  selection_confirmed = true;
                  break;
                }
              } else {
                // PRIMARY often arrives before an Electron or Gecko renderer
                // publishes its native selection. Stay within this phase's
                // deadline and never treat elapsed time as a word proof.
                if (initial_editor && !prepared_word_range)
                  prepared_word_range = native_word_range(
                      current, nullptr, &prepared_word_observed_us);
                if (prepared_word_range) {
                  selection_confirmed = true;
                  break;
                }
              }
            } else {
              confirmed_selection.reset();
            }
          } else if (prepared_selection) {
            prepared_selection_foreign = true;
          }
        } else {
          ++confirmation_read_failures;
        }
        if (!wait(Clock::now() + std::chrono::milliseconds{1})) {
          break;
        }
      }
      const bool confirmation_context_matches = context_matches();
      if (!selection_confirmed || !confirmed_selection ||
          !confirmation_context_matches) {
        const char *confirmation_failure =
            !confirmation_context_matches ? "selection_confirmation_context"
            : prepared_selection_foreign  ? "selection_confirmation_foreign"
            : !confirmed_selection        ? "selection_confirmation_missing"
                                          : "selection_confirmation_unstable";
        outcome.rejection_stage = confirmation_failure;
        std::fprintf(
            stderr,
            "[punto] Selection confirmation failed stage=%s reads=%zu "
            "read_failures=%zu expected_reads=%zu prepared=%d stable=%d\n",
            confirmation_failure, confirmation_reads,
            confirmation_read_failures, confirmation_expected_reads,
            prepared_selection != nullptr, prepared_selection_stable);
        if (!cleanup_prepared_selection(true) &&
            outcome.rejection_stage == confirmation_failure) {
          outcome.rejection_stage = "selection_confirmation_cleanup_unresolved";
        }
        return outcome;
      }
      if (inverse) {
        break;
      }
      outcome.rejection_stage = current_word ? "current_word_boundary_range"
                                             : "auto_word_boundary_range";
      std::uint64_t step_observed_us = prepared_word_observed_us;
      const auto native = prepared_word_range
                              ? prepared_word_range
                              : native_word_range(*confirmed_selection, nullptr,
                                                  &step_observed_us);
      const auto extent = utf8_codepoint_count(confirmed_selection->text);
      if (!native || extent > kMaxCharacters + 1 || !context_matches()) {
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      if (!current_word) {
        if (!native->at_word_start) {
          outcome.rejection_stage = "auto_incomplete_word";
          (void)cleanup_prepared_selection(false);
          return outcome;
        }
        break;
      }
      const char *begin = confirmed_selection->text.data();
      const char *token_end = begin + confirmed_selection->text.size();
      // Preserve trailing whitespace while locating the last actual token.
      while (token_end != begin) {
        const auto previous = g_utf8_find_prev_char(begin, token_end);
        if (!g_unichar_isspace(g_utf8_get_char(previous)))
          break;
        token_end = previous;
      }
      const char *token_start = token_end;
      while (token_start != begin) {
        const auto previous = g_utf8_find_prev_char(begin, token_start);
        if (g_unichar_isspace(g_utf8_get_char(previous)))
          break;
        token_start = previous;
      }
      if (token_start != begin && token_end != begin)
        proven_word_start =
            native->start + static_cast<std::int32_t>(
                                g_utf8_pointer_to_offset(begin, token_start));
      if (token_end != begin && token_start == begin && native->at_word_start)
        break;
      const bool trim_front =
          proven_word_start && native->start < *proven_word_start;
      if ((!trim_front &&
           (native->start == 0 || extent >= kMaxCharacters + 1)) ||
          ++boundary_steps > 2 * (kMaxCharacters + 1)) {
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      const auto revalidated =
          clipboard_->get_text_with_owner(Selection::Primary, deadline);
      if (revalidated &&
          !clipboard_->primary_owner_continuous(*confirmed_selection,
                                                *revalidated))
        prepared_selection_foreign = true;
      if (!revalidated || !same_selection(*confirmed_selection, *revalidated) ||
          !stroke_map_matches() || !context_matches()) {
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      if (prepared_selection_forward) {
        const auto selected = observe_gui(deadline);
        if (selected.status != AccessibleStatus::Observed ||
            !orient_native_selection(*revalidated, selected.range, false,
                                     &step_observed_us)) {
          (void)cleanup_prepared_selection(false);
          return outcome;
        }
        prepared_selection_forward = false;
      } else if (!editor_matches(native, &step_observed_us)) {
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      const auto step_admit_until =
          observation_valid_until(step_observed_us, deadline);
      if (!step_admit_until || !lease->valid() ||
          !keyboard_binding.poll_valid(connection, *step_admit_until)) {
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      pending_word_step = AccessibleRange{
          native->start + (trim_front ? 1 : -1), native->end, {}};
      current_word_extending = true;
      confirmed_selection.reset();
      const bool step_accepted = tap(
          connection, keyboard_binding, trim_front ? kRight : kLeft, true,
          deadline, false, nullptr, nullptr, nullptr, nullptr,
          *step_admit_until);
      if (!step_accepted) {
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
    }
    // A later endpoint is valid only for the physical text still arriving.
    if (manual_caret_advanced &&
        !confirmed_selection->text.ends_with(request.expected)) {
      outcome.rejection_stage = "current_word_caret_drift";
      (void)cleanup_prepared_selection(false);
      return outcome;
    }
    const bool capitalized = !current_word && !inverse &&
                             confirmed_selection->text != request.expected;
    if (current_word || capitalized) {
      if (!begin_phase_budget(kMacroBudget, hard_deadline - kMacroBudget -
                                                kDesktopLayoutCleanupBudget)) {
        outcome.rejection_stage = "current_word_plan_budget";
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      // Receiving a bounded cleanup receipt is not permission to replay it.
      if (utf8_codepoint_count(confirmed_selection->text) > kMaxCharacters ||
          !g_utf8_validate(
              confirmed_selection->text.data(),
              static_cast<gssize>(confirmed_selection->text.size()), nullptr)) {
        outcome.rejection_stage = "current_word_range_limit";
        (void)cleanup_prepared_selection(false);
        return outcome;
      }
      outcome.original = confirmed_selection->text;
      if (capitalized) {
        const auto &first = replacement->front().text;
        outcome.replacement =
            invert_case(first) + request.replacement.substr(first.size());
        auto &key = outcome.replacement_keys.front();
        key.shifted = !key.shifted;
      } else if (request.operation == WordEditOperation::CurrentWordCase) {
        outcome.replacement = invert_case(outcome.original);
        outcome.replacement_keys = replacement_physical_keys(
            connection, *keyboard, outcome.original, outcome.replacement,
            request.source_layout, outcome.target_layout,
            initial_state->locked_mods, deadline, request.source_keys);
      } else {
        outcome.rejection_stage = "current_word_text_plan";
        const int from =
            source_group(outcome.original, request.source_layout, *keyboard);
        const auto converted = transform_layout(
            connection, *keyboard, outcome.original, from,
            initial_state->locked_mods, deadline,
            from == request.source_layout ? std::span{request.source_keys}
                                          : std::span<const KeyEntry>{},
            false, &outcome.replacement_keys);
        if (!converted) {
          (void)cleanup_prepared_selection(false);
          return outcome;
        }
        outcome.replacement = *converted;
        outcome.target_layout = 1 - from;
      }
      paste_word = outcome.original.find('\t') != std::string::npos ||
                   outcome.replacement.find('\t') != std::string::npos;
      const bool candidate_interior_current_word =
          current_word && !capitalized && paragraph_word && !terminal &&
          kind == ActiveWindowKind::Gui && !paste_word && !held_tab_paste &&
          confirmed_interior_paragraph && initial_editor &&
          !initial_editor->object.empty() && initial_editor->object != "/" &&
          single_trailing_space_pair(outcome.original, outcome.replacement) &&
          !has_unsupported_trailing_whitespace(outcome.original,
                                               outcome.replacement);
      std::vector<Stroke> no_expected;
      if (candidate_interior_current_word) {
        const int original_group =
            source_group(outcome.original, request.source_layout, *keyboard);
        auto planned_original =
            plan_text(outcome.original, keyboard->alphabet,
                      static_cast<std::uint8_t>(original_group));
        auto planned_replacement =
            plan_text(outcome.replacement, keyboard->alphabet,
                      static_cast<std::uint8_t>(outcome.target_layout));
        if (planned_original && !planned_original->empty() &&
            planned_replacement && !planned_replacement->empty() &&
            outcome.replacement != outcome.original &&
            resolve_locked_levels(connection, initial_state->locked_mods,
                                  keyboard->num_lock_mask,
                                  keyboard->xkb_map_identity, *planned_original,
                                  *planned_replacement, deadline) &&
            is_plain_space_stroke(planned_original->back(),
                                  planned_original->back().group) &&
            is_plain_space_stroke(planned_replacement->back(),
                                  planned_replacement->back().group)) {
          replacement = std::move(planned_replacement);
          validated_paste_space.reset();
          direct_replay_interior_paragraph = true;
        }
      }
      // A flat text object can contain punctuation with no physical key too.
      // Choose the delivery method before attempting any replacement.
      const bool gui_word = current_word && !capitalized && !terminal &&
                            kind == ActiveWindowKind::Gui;
      if (!gui_word || !paragraph_word)
        replacement =
            plan_text(outcome.replacement, keyboard->alphabet,
                      static_cast<std::uint8_t>(outcome.target_layout));
      if (direct_replay_interior_paragraph && current_word) {
        // Guarded interior direct replay was already planned and resolved.
      } else if (gui_word && (paragraph_word || !replacement)) {
        std::vector<Stroke> space_replacement;
        replacement.reset();
        validated_paste_space.reset();
        const bool wants_space =
            !paste_word && outcome.replacement.ends_with(' ');
        if (wants_space) {
          if (const auto space_stroke =
                  prepare_space_stroke(outcome.target_layout)) {
            space_replacement.push_back(*space_stroke);
          }
        }
        std::array<PrintableKeys, 2> resolved_printable{};
        if ((!paragraph_word && !paste_word &&
             !protected_forward_inverse_eligible(outcome.original,
                                                 outcome.replacement)) ||
            !valid_paste_only_text(outcome.replacement) ||
            outcome.replacement == outcome.original ||
            !resolve_locked_levels(connection, initial_state->locked_mods,
                                   keyboard->num_lock_mask,
                                   keyboard->xkb_map_identity, no_expected,
                                   space_replacement, deadline, false,
                                   Translation::None, {}, false,
                                   &resolved_printable,
                                   &keyboard->modifier_masks)) {
          outcome.rejection_stage = "current_word_text_plan";
          (void)cleanup_prepared_selection(false);
          return outcome;
        }
        printable_keys_by_group = resolved_printable;
        if (wants_space && space_replacement.size() == 1 &&
            is_plain_space_stroke(space_replacement.front(),
                                  outcome.target_layout)) {
          validated_paste_space = space_replacement.front();
        }
      } else {
        std::array<PrintableKeys, 2> resolved_printable{};
        if (!replacement || replacement->empty() ||
            outcome.replacement == outcome.original ||
            !resolve_locked_levels(connection, initial_state->locked_mods,
                                   keyboard->num_lock_mask,
                                   keyboard->xkb_map_identity, no_expected,
                                   *replacement, deadline, false,
                                   Translation::None, {}, false,
                                   &resolved_printable,
                                   &keyboard->modifier_masks)) {
          outcome.rejection_stage = "current_word_text_plan";
          (void)cleanup_prepared_selection(false);
          return outcome;
        }
        printable_keys_by_group = resolved_printable;
        if (direct_replay_interior_paragraph &&
            (paste_word ||
             !single_trailing_space_pair(outcome.original,
                                         outcome.replacement) ||
             has_unsupported_trailing_whitespace(outcome.original,
                                                 outcome.replacement) ||
             !is_plain_space_stroke(replacement->back(),
                                    replacement->back().group))) {
          direct_replay_interior_paragraph = false;
        }
      }
    }
    remember_position(*initial_editor);
    const bool long_case_word =
        chromium_editor && !paragraph_word && !held_tab_paste && !paste_word &&
        request.operation == WordEditOperation::CurrentWordCase && replacement &&
        outcome.target_layout == group && outcome.replacement_position &&
        std::ssize(*replacement) > kBrowserReplayStrokeLimit &&
        protected_forward_inverse_eligible(outcome.original,
                                           outcome.replacement);
    long_case_paste = long_case_word || case_paste_inverse;
    // Code can refresh focus even on short words. In a browser preserve the
    // clipboard owner while one raw-input check per key fits the replay budget.
    const bool layout_word_paste =
        renderer_layout && !paragraph_word && !paste_word && replacement &&
        replacement->size() > 1 &&
        (renderer == GuiRenderer::Code ||
         std::ssize(*replacement) > kBrowserReplayStrokeLimit) &&
        protected_forward_inverse_eligible(outcome.original,
                                           outcome.replacement) &&
        ((!ends_with_whitespace(outcome.original) &&
          !ends_with_whitespace(outcome.replacement)) ||
         (confirmed_paragraph_extent() && !confirmed_interior_paragraph &&
          single_trailing_space_pair(outcome.original, outcome.replacement) &&
          is_plain_space_stroke(replacement->back(), outcome.target_layout)));
    if (paste_word || long_case_paste || layout_word_paste || !replacement ||
        (paragraph_word && !direct_replay_interior_paragraph)) {
      PasteRefusal refusal{};
      paste_replacement(confirmed_selection.get(), false, 0, &refusal);
      if (cleanup_failed_paste_layout_preflight(refusal))
        return outcome;
      if (outcome.status == WordEditStatus::Dispatched)
        outcome.layout_word_pasted = layout_word_paste || long_case_paste;
      if (outcome.status == WordEditStatus::PreparedNotReplayed) {
        const bool cleaned =
            cleanup_selection(*confirmed_selection, hard_deadline);
        if (cleaned && inverse && request.protected_space_inverse() &&
            refusal != PasteRefusal::None && !preparation_lineage_revoked &&
            !focus_return_pending && !cancelled && lease->valid() &&
            connection.is_open()) {
          if (group != initial_state->group) {
            const auto saved_stage = outcome.rejection_stage;
            const auto saved_transition = outcome.layout_transition;
            if (begin_phase_budget(kDesktopLayoutCleanupBudget, hard_deadline) &&
                context_matches() &&
                ensure_layout(initial_state->group, true)) {
              outcome.layout_transition =
                  DesktopLayoutTransitionState::NotRequested;
            } else {
              outcome.layout_transition = saved_transition;
            }
            outcome.rejection_stage = saved_stage;
          }
          if (group == initial_state->group && !preparation_lineage_revoked &&
              !focus_return_pending && !cancelled && lease->valid() &&
              connection.is_open()) {
            outcome.status = WordEditStatus::Rejected;
            outcome.rejection_stage = "inverse_prepared_clean";
            retain_completed_selection(*confirmed_selection);
            outcome.allow_native_undo_fallback = false;
          }
        }
      }
      return outcome;
    }
    prepared_owner = confirmed_selection->owner;
    capture_prepared_receipt();
  }

  {
    outcome.rejection_stage = "layout_transition_preflight";
    validate_transition_raw_keys =
        observe_gui_word_transition &&
        outcome.target_layout != initial_state->group;
    if (!finish_layout()) {
      cleanup_failed_layout_preflight();
      return outcome;
    }
    validate_transition_raw_keys = false;
    outcome.rejection_stage = "selection_revalidation";
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_before_selection_revalidation();
#endif
    (void)clipboard_->pump_events();
    const auto revalidated =
        clipboard_->get_text_with_owner(Selection::Primary, deadline);
    if (revalidated &&
        !same_selection(prepared_receipt->selection, *revalidated)) {
      if (!clipboard_->primary_owner_continuous(prepared_receipt->selection,
                                                *revalidated)) {
        prepared_selection_foreign = true;
      } else if (revalidated->text == prepared_receipt->selection.text &&
                 context_matches(false, true) && native_word_range(*revalidated)) {
        prepared_receipt->selection = *revalidated;
      }
    }
    if (!revalidated ||
        !same_selection(prepared_receipt->selection, *revalidated) ||
        !context_matches(false, true)) {
      (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
      return outcome;
    }
    if (held_tab_paste) {
      // GTK retains the source widget for a whole paste, unlike later key
      // strokes that a nested deletion handler can deliver to a new focus.
      PasteRefusal refusal{};
      paste_replacement(&prepared_receipt->selection, false, 0, &refusal);
      if (!cleanup_failed_paste_layout_preflight(refusal) &&
          outcome.status == WordEditStatus::PreparedNotReplayed) {
        (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
      }
      return outcome;
    }
  }

  outcome.rejection_stage = "replacement_replay";
  if (!begin_phase_budget(kTotalMacroBudget,
                          hard_deadline - kDesktopLayoutCleanupBudget)) {
    (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
    return outcome;
  }
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
  punto_e2e_before_word_replay();
#endif
  // Counted corrections and inverses can be redirected by the same input
  // handlers as a manually selected word. All direct edits share this proof.
  if (!initial_editor) {
    (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
    return outcome;
  }
  const auto end = static_cast<std::int64_t>(
      std::max(initial_editor->caret, initial_editor->selection_end));
  const auto source_chars =
      static_cast<std::int64_t>(utf8_codepoint_count(outcome.original));
  if (source_chars <= 0 || end < source_chars ||
      initial_editor->object.empty() || initial_editor->object == "/") {
    (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
    return outcome;
  }
  const auto start = end - source_chars;
  auto count = initial_editor->character_count;
  if (count < end) {
    gchar *hash = g_compute_checksum_for_data(
        G_CHECKSUM_SHA256,
        reinterpret_cast<const guchar *>(outcome.original.data()),
        outcome.original.size());
    const auto proof = paragraph_selection_proof(
        initial_editor->object,
        {static_cast<std::int32_t>(start), static_cast<std::int32_t>(end), hash});
    g_free(hash);
    if (!proof) {
      (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
      return outcome;
    }
    count = proof->character_count;
  }
  const ReplayTarget replay_target{initial_editor->object, start, end,
                                    count - source_chars};
  bool replacement_replayed = true;
  bool replacement_started = false;
  std::size_t replayed_strokes = 0;
  for (const auto &stroke : *replacement) {
    ReplayStrokeBudget stroke_budget{deadline, {}};
    if (!context_matches() || (!replacement_started && !editor_matches())) {
      log_selection_refusal("replay_context", replayed_strokes);
      replacement_replayed = false;
      break;
    }
    if (stroke.group != group) {
      outcome.rejection_stage = "replay_layout";
      if (!ensure_layout(stroke.group) ||
          !begin_phase_budget(kTotalMacroBudget,
                              hard_deadline - kDesktopLayoutCleanupBudget) ||
          !context_matches() || (!replacement_started && !editor_matches())) {
        replacement_replayed = false;
        break;
      }
    }
    if (replacement_started) {
      const auto ready = replay_position_ready(replay_target, replayed_strokes);
      if (!ready) {
        log_selection_refusal("replay_context", replayed_strokes);
        replacement_replayed = false;
        break;
      }
      stroke_budget = *ready;
    } else {
      // The first key still needs the original selection and ownership.
      if (!stroke_map_matches()) {
        log_selection_refusal("replay_tap", replayed_strokes);
        (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
        replacement_replayed = false;
        break;
      }
      std::uint64_t observed_us = 0;
      if (!selection_source_matches(prepared_receipt->selection,
                                    SelectionCheck::Describe, true,
                                    &observed_us)) {
        outcome.rejection_stage = "word_source_before_replay";
        (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
        replacement_replayed = false;
        break;
      }
      if (current_word &&
          Clock::now() + kMacroBudget + kDesktopLayoutCleanupBudget >=
              hard_deadline) {
        outcome.rejection_stage = "current_word_replay_budget";
        (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
        replacement_replayed = false;
        break;
      }
      const auto ready = admit_replay_stroke(observed_us, deadline);
      if (!ready) {
        outcome.rejection_stage = "word_source_before_replay";
        (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
        replacement_replayed = false;
        break;
      }
      stroke_budget = *ready;
    }
    bool stroke_queued = false;
    const bool accepted =
        tap(connection, keyboard_binding, stroke.key, stroke.shifted,
            stroke_budget.completion, false, &stroke_queued, nullptr, nullptr,
            nullptr, stroke_budget.admit_until, true);
    if (stroke_queued) {
      replacement_started = true;
      outcome.status = WordEditStatus::PartialFailure;
    }
    if (!accepted) {
      log_selection_refusal("replay_tap", replayed_strokes);
      if (!replacement_started) {
        if (keyboard_binding.intervening_input_rejected()) {
          invalidate_retained_context();
        } else {
          (void)cleanup_and_retain(prepared_receipt, true, hard_deadline);
        }
      }
      replacement_replayed = false;
      break;
    }
    ++replayed_strokes;
  }
  if (replacement_replayed &&
      !replay_position_ready(replay_target, replayed_strokes)) {
    replacement_replayed = false;
  }
  if (!replacement_replayed || !renew_budget(kMacroBudget)) {
    if (replacement_started) {
      outcome.replacement_position.reset();
      outcome.allow_native_undo_fallback = false;
    }
    return outcome;
  }
  outcome.rejection_stage = "layout_transition_finalize";
  if (finish_layout()) {
    outcome.status = WordEditStatus::Dispatched;
    revoked_word_context_.reset();
    retained_word_selection_ = std::move(prepared_receipt);
    current_receipt_active = retained_word_selection_ != nullptr;
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
    punto_e2e_after_word_dispatch(false);
#endif
    // Server acceptance can precede the client's processing of the replacement.
    // Let our prepared selection settle before another word macro's preflight.
    while (prepared_owner != XCB_WINDOW_NONE && context_matches(true, true) &&
           Clock::now() < deadline) {
      x11_detail::XcbOperationResult owner_result{};
      const auto current_owner = read_reply<xcb_get_selection_owner_reply_t>(
          connection,
          xcb_get_selection_owner(connection.get(), XCB_ATOM_PRIMARY).sequence,
          deadline, &owner_result);
#if defined(PUNTO_EVENT_LOOP_E2E_TESTING)
      punto_e2e_before_post_dispatch_wait();
#endif
      if (!current_owner) {
        if (owner_result != x11_detail::XcbOperationResult::TimedOut) {
          invalidate_retained_context();
        }
        break;
      }
      if (current_owner->owner != prepared_owner) {
        break;
      }
      if (!wait(Clock::now() + std::chrono::milliseconds{1})) {
        break;
      }
    }
    if (retained_word_selection_ && !settlement_poll_expired) {
      if (lease->valid() && !focus_return_pending) {
        // Replies can queue events after the last poll, even on normal exit.
        (void)keyboard_binding.poll_valid(connection, Clock::now(),
                                          &settlement_poll_expired);
      }
      if (!settlement_poll_expired)
        invalidate_retained_context();
    }
    current_receipt_active = false;
  }
  return outcome;
}

} // namespace punto
