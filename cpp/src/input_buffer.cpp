/**
 * @file input_buffer.cpp
 * @brief Реализация буфера ввода
 */

#include "punto/input_buffer.hpp"
#include "punto/asm_utils.hpp"

#include <algorithm>
#include <cstring>
#include <linux/input.h>
#include <utility>

namespace punto {

bool InputBuffer::push_char(ScanCode code, bool shifted) noexcept {
  if (current_overflowed_) {
    return false;
  }

  if (current_len_ >= kMaxWordLen) {
    current_len_ = 0;
    set_last_word({}, {});
    current_overflowed_ = true;
    return false;
  }

  // Only spaces can be reopened after erasing the entire following word.
  if (current_len_ == 0 && (!last_len_ || !trailing_len_ ||
                            !std::ranges::all_of(trailing(), [](ScanCode code) {
                              return code == KEY_SPACE;
                            }))) {
    set_last_word({}, {});
  }

  current_buf_[current_len_] = KeyEntry{code, shifted};
  ++current_len_;
  return true;
}

bool InputBuffer::pop_char() noexcept {
  if (current_len_ > 0) {
    --current_len_;
    return true;
  }
  return false;
}

bool InputBuffer::pop_space() noexcept {
  if (current_len_ || current_overflowed_ || !last_len_ || !trailing_len_)
    return false;
  const auto suffix = trailing();
  if (!std::all_of(suffix.begin(), suffix.end(),
                   [](ScanCode code) { return code == KEY_SPACE; }))
    return false;
  if (--trailing_len_ == 0) {
    std::copy_n(last_buf_.begin(), last_len_, current_buf_.begin());
    current_len_ = last_len_;
    set_last_word({}, {});
  }
  return true;
}

void InputBuffer::set_last_word(std::span<const KeyEntry> entries,
                                WordContext context) noexcept {
  if (entries.empty() || entries.size() > last_buf_.size()) {
    last_len_ = trailing_len_ = 0;
    last_context_ = {};
    return;
  }
  if (entries.data() != last_buf_.data())
    std::copy(entries.begin(), entries.end(), last_buf_.begin());
  last_len_ = entries.size();
  last_context_ = std::move(context);
}

void InputBuffer::commit_word(WordContext context) noexcept {
  if (current_overflowed_) {
    current_len_ = 0;
    trailing_len_ = 0;
    current_overflowed_ = false;
    return;
  }

  if (current_len_ > 0) {
    set_last_word(current_word(), std::move(context));
    current_len_ = 0;
    trailing_len_ = 0;
  }
}

void InputBuffer::reset_all() noexcept {
  current_len_ = 0;
  set_last_word({}, {});
  current_overflowed_ = false;

  // Ассемблерная оптимизация для очистки памяти
  asm_utils::fast_zero_buffer(current_buf_.data(),
                              current_buf_.size() * sizeof(KeyEntry) / 8);
  asm_utils::fast_zero_buffer(last_buf_.data(),
                              last_buf_.size() * sizeof(KeyEntry) / 8);
  asm_utils::fast_zero_buffer(trailing_buf_.data(),
                              trailing_buf_.size() * sizeof(ScanCode) / 8);
}

void InputBuffer::reset_current() noexcept {
  if (current_len_ > 0)
    trailing_len_ = 0;
  current_len_ = 0;
  current_overflowed_ = false;
}

bool InputBuffer::replace_active_word(
    std::span<const KeyEntry> entries) noexcept {
  if (entries.empty() || entries.size() != get_active_word().size())
    return false;
  auto &buffer = current_len_ > 0 ? current_buf_ : last_buf_;
  std::copy(entries.begin(), entries.end(), buffer.begin());
  return true;
}

bool InputBuffer::push_trailing(ScanCode code) noexcept {
  if (trailing_len_ >= kMaxWordLen) {
    // A manual correction must replay the complete suffix. Once it no longer
    // fits, discard both pieces rather than correcting a stale word while
    // silently omitting part of what the user typed.
    set_last_word({}, {});
    return false;
  }
  trailing_buf_[trailing_len_] = code;
  ++trailing_len_;
  return true;
}

void InputBuffer::reset_trailing() noexcept { trailing_len_ = 0; }

std::span<const KeyEntry> InputBuffer::get_active_word() const noexcept {
  if (current_len_ > 0) {
    return current_word();
  }
  return last_word();
}

std::span<const KeyEntry> InputBuffer::current_word() const noexcept {
  return std::span{current_buf_.data(), current_len_};
}

std::span<const KeyEntry> InputBuffer::last_word() const noexcept {
  return std::span{last_buf_.data(), last_len_};
}

std::span<const ScanCode> InputBuffer::trailing() const noexcept {
  return std::span{trailing_buf_.data(), trailing_length()};
}

std::size_t InputBuffer::current_length() const noexcept {
  return current_len_;
}

std::size_t InputBuffer::last_length() const noexcept { return last_len_; }

std::size_t InputBuffer::trailing_length() const noexcept {
  return current_len_ ? 0 : trailing_len_;
}

bool InputBuffer::current_overflowed() const noexcept {
  return current_overflowed_;
}

} // namespace punto
