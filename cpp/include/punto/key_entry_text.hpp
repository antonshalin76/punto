/**
 * @file key_entry_text.hpp
 * @brief Утилиты конвертации KeyEntry -> текст (QWERTY / видимый UTF-8)
 *
 * Нужны для oneshot-замен через Clipboard+Paste: вместо посимвольного retype
 * мы вычисляем итоговую строку и вставляем её одной операцией.
 */

#pragma once

#include <linux/input.h>

#include <optional>
#include <span>
#include <string>
#include <string_view>

#include "punto/scancode_map.hpp"
#include "punto/text_processor.hpp"
#include "punto/types.hpp"

namespace punto {

namespace detail {

[[nodiscard]] constexpr char apply_shift_to_qwerty_char(char c) noexcept {
  // Буквы
  if (c >= 'a' && c <= 'z') {
    return static_cast<char>(c - 32);
  }

  // Цифры и знаки (US layout)
  switch (c) {
  case '1':
    return '!';
  case '2':
    return '@';
  case '3':
    return '#';
  case '4':
    return '$';
  case '5':
    return '%';
  case '6':
    return '^';
  case '7':
    return '&';
  case '8':
    return '*';
  case '9':
    return '(';
  case '0':
    return ')';

  case '[':
    return '{';
  case ']':
    return '}';
  case ';':
    return ':';
  case 0x27: // '\''
    return '"';
  case '`':
    return '~';
  case ',':
    return '<';
  case '.':
    return '>';
  case '/':
    return '?';
  case 0x5C: // backslash
    return '|';
  case '-':
    return '_';
  case '=':
    return '+';

  default:
    break;
  }

  return c;
}

} // namespace detail

/// Конвертирует последовательность KeyEntry (скан-коды + shift) в
/// QWERTY-строку.
///
/// Важно: это НЕ «видимый текст» в русской раскладке. Для RU раскладки
/// используйте qwerty_to_visible_text(..., layout=1), которая делает EN->RU
/// маппинг.
[[nodiscard]] inline std::string
key_entries_to_qwerty(std::span<const KeyEntry> entries) {
  std::string out;
  out.reserve(entries.size());

  for (const auto &e : entries) {
    if (e.code == KEY_SPACE) {
      out.push_back(' ');
      continue;
    }
    if (e.code == KEY_TAB) {
      out.push_back('\t');
      continue;
    }

    if (e.code >= kScancodeToChar.size()) {
      continue;
    }

    char c = kScancodeToChar[e.code];
    if (c == '\0') {
      continue;
    }

    if (e.shifted && !is_keypad_text_key(e.code)) {
      c = detail::apply_shift_to_qwerty_char(c);
    }

    out.push_back(c);
  }

  return out;
}

/// Применяет «видимую» раскладку к QWERTY-строке.
/// layout: 0=EN, 1=RU.
[[nodiscard]] inline std::string qwerty_to_visible_text(std::string_view qwerty,
                                                        int layout) {
  if (layout == 0) {
    return std::string{qwerty};
  }
  if (layout == 1) {
    return en_to_ru(qwerty);
  }

  // Fail-fast: некорректное значение раскладки.
  return {};
}

/// Конвертирует KeyEntry -> «видимый» текст в заданной раскладке.
/// layout: 0=EN, 1=RU.
[[nodiscard]] inline std::string
key_entries_to_visible_text(std::span<const KeyEntry> entries, int layout) {
  std::string text;
  for (const auto &entry : entries) {
    if (is_keypad_text_key(entry.code)) {
      if (entry.code == KEY_KPDOT)
        text += layout == 1 ? ',' : '.';
      else
        text += kScancodeToChar[entry.code];
    } else {
      text += qwerty_to_visible_text(
          key_entries_to_qwerty(std::span{&entry, 1}), layout);
    }
  }
  return layout == 0 || layout == 1 ? text : std::string{};
}

/// Как key_entries_to_visible_text, но fail-fast если какие-то скан-коды не
/// удалось смэппить в QWERTY (чтобы не терять символы при oneshot-замене).
[[nodiscard]] inline std::optional<std::string>
key_entries_to_visible_text_checked(std::span<const KeyEntry> entries,
                                    int layout, bool caps = false,
                                    bool num = true) {
  if (layout != 0 && layout != 1)
    return std::nullopt;
  std::string visible;
  for (auto entry : entries) {
    if (is_keypad_numeric(entry.code) && (!num || entry.shifted))
      return std::nullopt;
    if (caps && !is_keypad_text_key(entry.code)) {
      const KeyEntry base{entry.code, false};
      if (count_letters(
              key_entries_to_visible_text(std::span{&base, 1}, layout))
              .second != 0)
        entry.shifted = !entry.shifted;
    }
    auto text = key_entries_to_visible_text(std::span{&entry, 1}, layout);
    if (text.empty())
      return std::nullopt;
    visible += text;
  }
  return visible;
}

} // namespace punto
