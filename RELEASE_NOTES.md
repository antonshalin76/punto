# Punto Switcher 2.8.24 — меньше ожиданий при работе с X11

Сокращено время, в течение которого запись в буфер обмена может
задерживать работу других окон. Запрос владельца одновременно позволяет
проверить предыдущую операцию X11. После записи Punto сразу ставит
освобождение сервера в очередь и проверяет все подтверждения до вставки.
Это относится к автоматической и ручной замене и возврату буфера.

Лимит 10 мс сохранён. Если X11 не успел подтвердить захват, замена
пропускается. При потере подтверждения записи Punto не повторяет её
вслепую. Новое копирование в другой программе имеет приоритет.

# Punto Switcher 2.8.23 — замена после копирования из браузера

Исправлен повторяющийся отказ `clipboard_snapshot_targets` после Ctrl+C
в Chromium. Общий механизм временной вставки сохраняет двоичные данные
`chromium/x-…` вместе с остальными представлениями буфера. Содержимое этих
данных не разбирается. Сохранены ограничения размера, проверка владельца
и отказ при непереносимых форматах.

Проверки охватывают Pause и AUTO в редактируемом абзаце Chrome, Shift+Pause
на выделении с символами вне раскладки, Tab с переходом в другое поле GTK
и автозамену с немедленной отменой в терминале VTE.

# Punto Switcher 2.8.22 — исправление слова целиком

- Backspace после одного или нескольких пробелов возвращает в буфер прежние
  клавиши слова вместе с регистром. Это работает и после полного удаления
  следующего слова. Tab в историю пробелов не входит.
- В X11 ручная коррекция и автоматическая смена раскладки по Space и Tab
  проверяют границу выделения через сеансовый helper. Символ слева остаётся
  внутри helper. Если история содержит только окончание, автозамена
  пропускается. Pause может восстановить слово по содержимому поля.
- При смене раскладки в начале абзаца учитывается автоматическая заглавная
  буква редактора. Ctrl+Z восстанавливает исходный регистр. Команда Pause
  сохраняет буквальную табуляцию и учитывает клавиши цифрового блока.
- При продолжении ввода после ручной правки Punto проверяет фокус поля
  заново. После краткой недоступности помощника можно снова нажать Pause.
  В редакторах Chromium с отдельными объектами абзацев Punto проверяет
  абзац и вставляет слово целиком. Для такой вставки нужно восстановимое
  содержимое буфера обмена. При восстановлении может смениться владелец X11.
- Для отмены замены слова Ctrl+Z проверяет поле, позицию конца замены
  и сам текст. Перенос курсора к такому же слову не даёт права менять его.
- В терминале перед каждой заменой с удалением Punto дважды сверяет
  слово с видимым текстом и проверяет пробельную границу слева. Обе проверки
  требуют ту же панель, в которой начался набор слова. Enter
  в соседнем окне или панели не подтверждает границу слова. Ctrl+Z привязан
  к исходной панели даже при совпадении текста. Без AT-SPI
  такая замена пропускается, в том числе по Pause и при отмене. Команды
  для выделения по-прежнему вставляют результат без удаления истории.
  Ctrl+Z не удаляет такую вставку, поскольку позиция записи в PTY неизвестна.
- Ручной выбор сохраняется и после повторного набора и удаления следующего
  слова. Pause учитывает фактический тип клавиши XKB при смене регистра
  редактором, сохраняя десятичный знак цифрового блока.
- Для работы нужны совместимые версии daemon и helper, X11, раскладки EN/RU
  и доступный интерфейс редактирования. Проверки точного выделения могут
  отклонять замену в нестандартных полях и редакторах без AT-SPI.

# Punto Switcher 2.8.21 — раскладка после преобразования выделенных знаков

- Shift+Pause учитывает однозначный источник знаков без букв. Выделенный `№`
  преобразуется в `#` с активной EN; `@#$^&` — в `"№;:?` с активной RU,
  даже если системная раскладка уже была целевой до команды.
- Для неоднозначных общих знаков, например `:`, сохраняется выбор по активной
  раскладке. Происхождение numpad в произвольном выделении не восстанавливается
  из одного текста; используется основная клавиатура.
- Повторно проверены все заявленные Pause-комбинации, Ctrl+Z и явное обучение.
  Функциональность2.8.20 и защитные проверки сохранены.

## Punto Switcher 2.8.20 — обратное преобразование клавиш

- Повторный Pause сохраняет физическое происхождение numpad: `g.` → `п,`
  → `g.`, `g/` → `п/` → `g/`. Цифровой ряд и знаки с Shift проверяются
  по фактической XKB-карте в обе стороны.
- После смены регистра история содержит новые проверенные уровни Shift;
  следующая смена раскладки в терминале учитывает уже изменённый регистр.
- Ctrl+Z и завершающие пробелы сохраняют подтверждённое происхождение
  клавиш. Оно привязано к полному тексту и редактору; другое поле не может
  использовать старую историю.
- Автокоррекция после пробела распознаёт окончания на знаках числового ряда
  и numpad и преобразует их по исходным физическим клавишам: `pyftim&` →
  `знаешь?`, `фаеук,` → `after?`. Точка основного ряда становится `ю`,
  а десятичный разделитель numpad — запятой. Shift и Caps учитываются
  отдельно для исходной и целевой раскладок.
- Для произвольного выделения остаётся преобразование через основную
  клавиатуру: физическое происхождение вставленного текста неизвестно.
  Лимиты, защитные проверки и GNOME bridge не меняются.

Проверки: [рабочий план](protocol/key-roundtrip-plan-20261102.md).

## Punto Switcher 2.8.19 — границы ручного преобразования

- Pause и Ctrl+Pause преобразуют весь фрагмент перед курсором до пробельного
  символа или начала поля, включая дефисы и внутреннюю пунктуацию.
  Устаревшая история набора не заменяет проверку фактического текста редактора.
- Каждый дополнительный шаг выделения требует точного нового native-диапазона
  и PRIMARY. Пробельная граница проверяется до преобразования; завершающие
  разделители сохраняются. Лимит128 символов и прежние сроки остаются.
- После обнаружения чужого выделения поздний диапазон старой операции
  не разрешает ни замену, ни снятие нового выделения при очистке.
- Повторные чтения одного подтверждённого диапазона сокращены; до начала
  замены резервируется время на ввод и очистку без увеличения общего таймаута.
- Автоматическая словарная/N-граммная политика, GNOME bridge и D-Bus-протокол
  не меняются. Перезапуск графического сеанса не требуется.

Проверки: [рабочий план](protocol/whitespace-boundaries-plan-20261102.md).

## Punto Switcher 2.8.18 — уровни клавиш RU/EN

- Ручная смена раскладки учитывает физический Shift и текущий Caps Lock:
  `б/Б/,/<`, скобки и знаки цифрового ряда преобразуются через XKB-типы клавиш.
- У полностью подтверждённого набранного слова сохраняется происхождение
  numpad: `/` не становится точкой основной клавиатуры, десятичный разделитель
  использует фактическую карту. Навигация при Num Lock off и Shift+Num Lock
  не попадает в историю как цифры; внешняя смена lock-состояния сбрасывает её.
- Произвольное выделение использует основную клавиатуру под текущими locks.
  Если букв нет, направление задаёт активная раскладка. Терминал отклоняет
  неподтверждённую физическую историю до удаления текста.
- GNOME bridge и его D-Bus-протокол не меняются; перезапуск графической сессии
  не требуется. Подробные проверки и внедрение — в
  [рабочем плане](protocol/key-levels-plan-20261101.md).

## Punto Switcher 2.8.17 — явное обучение исключениям

Удерживайте Ctrl+Shift и дважды нажмите Backspace с отпусканием клавиши
между нажатиями, в течение2.5s после автоматического исправления. При успешном
возврате исходного слова Punto сохраняет исключение. Автоповтор не считается
вторым нажатием. Обычное удаление и Ctrl+Z больше не обучают исключения.

Жест требует того же подтверждённого поля без последующего ввода. Истечение
срока, смена поля, ошибка обратного преобразования или ручное исправление
не создают исключение. Начатый жест не удаляет текст в другом поле; отпускание
Ctrl/Shift отменяет захват. Вне допустимого контекста сочетание передаётся
приложению и не объявляется свободным во всех программах.

Старый список из12 случайно накопленных исключений очищен по запросу
пользователя. Новые записи сохраняются прежним защищённым хранилищем;
ручная коррекция остаётся доступной для исключённого слова.
Проверки и внедрение: [рабочий план](protocol/explicit-learning-gesture-plan-20261020.md).
Кандидат2.8.17 установлен локально и проверен в owned GTK-поле через установленный
daemon/uinput. Тестовое исключение удалено; список пуст. Контрольная сумма DEB
и фактический охват проверок приведены в рабочем плане.

## Punto Switcher 2.8.16 — вероятностный анализ и native-редакторы

- Неизвестное слово может сменить раскладку при сильных совместных признаках
  биграмм и триграмм. Словарь текущего языка, технические токены и неоднозначные
  окончания защищены. Сама опечатка сохраняется; в2.8.16 undo обучал исключения.
- Однобуквенное RU/EN-слово проверяется после согласования обоих соседей.
  Используются прежняя ограниченная история и точное подтверждение suffix.
- Допуск редактора учитывает несколько providers одного PID, включая Qt/GTK
  Telegram. Для providers без Collection добавлен bounded native tree; Qt Text
  properties читаются типизированным Get. Password-поля исключены.
- Обратное выделение GTK4 с пустым PRIMARY меняет направление только под
  native-проверками границ/SHA. Замена требует настоящего нового PRIMARY.
- Если приложение перехватывает одиночный Alt, для регистра выделения доступен
  существующий вариант RCtrl+Alt+Pause; LCtrl+LAlt+Pause остаётся транслитерацией.

Проверки и внедрение кандидата: [рабочий план](protocol/probabilistic-editor-coverage-plan-20261020.md).
Кандидат установлен локально; публикация в GitHub не выполнялась.
GTK/Chrome, Unknown и контекст проверены на host. Сам Telegram прошёл пять
хоткеев, Unknown AUTO, одиночную букву, следующий RU-символ и cleanup в
разрешённом пустом поле без отправки сообщений.

Native-приёмка на изолированных документах проходит для GTK3/4, Chromium,
Qt5, VS Code, GNOME Text Editor, Firefox и SWT Text. Отдельная host-приёмка
Telegram также прошла. WebKit cross-process, Writer без AT-SPI provider и произвольный
Unicode paste в Code не объявляются поддержанными по результатам этих проверок.

## Punto Switcher 2.8.15 — автокоррекция и выделение

Локальный кандидат r2 установлен, но не опубликован в GitHub. В реальных GTK
и Chrome прошли пять горячих клавиш, AUTO, слова пользователя, отказ/recovery,
следующий RU-символ и сохранность clipboard. Настройки и обучение сохранены.
Опубликованные файлы2.8.14 не меняются. Подробности — в рабочем плане.

- Исправлено преждевременное обрезание русских «ю», «б», «ж», «э» как
  пунктуации. Словарный анализ предпочитает полное известное слово.
- Origin редактора получает до100ms вместо20ms. Превышение срока не разрешает
  замену неподтверждённого текста и не блокирует следующую корректную операцию.
- Shift+Pause, Alt+Pause и Ctrl+Alt+Pause поддерживают подтверждённые plain-text
  выделения в Chromium между форматированными фрагментами и абзацами.
  Нативные границы и идентичность дочерних узлов перепроверяются перед заменой.
- Старые методы D-Bus, GNOME InputSource API, пользовательские настройки и
  словарная политика неизвестных слов не меняются. Обновляются daemon/helper;
  перезапуск GNOME Shell, IBus, GDM или графической сессии не нужен.
- В исходниках убран произвольный потолок32 зарегистрированных AT-SPI-приложений,
  блокировавший чтение любого редактора на загруженном desktop. Причинный
  private RED/GREEN на34 приложениях прошёл; лимиты ответа8KiB и времени
  сохранены. Финальные private-проверки: GTK accessibility14/14, crowded ASan1/1,
  Chromium ASan17/17. Повторная сборка/установка r2 и host-приёмка завершены.

Ограничения: однобуквенные слова при min_word_len=2 и неизвестные слова с
опечатками не обязаны исправляться автоматически. Вложенные таблицы, картинки,
несовпадение PRIMARY и неподтверждённые диапазоны по-прежнему дают безопасный
отказ. Это X11 replay с проверками, не атомарная транзакция редактора.
Текущие проверки и внедрение: [рабочий план](protocol/hotkeys-autocorrection-plan-20261020.md).

## Historical 2.8.14

## Changes

- Coherent X11 daemon, authenticated session helper, GNOME RU/EN bridge and tray.
  Startup requires typed desktop readiness instead of reporting partial success.
- Manual Pause conversion, Shift+Pause selection conversion and inverse/undo
  keep focus, text, layout, clipboard and modifier guards aligned.
- Selection-only commands require a current nonempty editor range matching
  PRIMARY, including after layout waits. Cached PRIMARY without a visible
  selection cannot append text; a safe refusal preserves ordinary Pause recovery.
- Explicit systemd state handling: transitions and failed services no longer
  masquerade as stopped writers. Helper retirement waits for backend shutdown.
- Session-helper protection permits read-only access to the user session bus.
- Sound settings open their own dialog instead of the general settings window.
- Bounded default build parallelism, explicit OpenSSL dependencies, package
  lifecycle/recovery checks and extended real-layout GTK/Chromium coverage.

## Installation and upgrades

The Debian package is built by `./build-deb.sh`; this command does not install
software or restart the running service. Install the release DEB through the
normal package manager. Preserve user configuration and learned exclusions.

When upgrading an already loaded GNOME extension, save documents and log out,
then log back in using Ubuntu/GNOME on Xorg. A machine reboot or forced Shell/
IBus restart is not required. Use `punto start` and `punto status` after login.

## Validation and boundaries

Qualified private suites cover GTK209, real-layout GTK/VTE14, Chromium114 plus
two real-layout cases, repeated conversion/recovery, sanitizers, package lifecycle
and exact-old-version recovery. Installed-host checks independently exercise
supported GTK/Chrome manual, selection, next-glyph, empty recovery, Space-auto,
clipboard and modifier behavior through the installed daemon/uinput pipeline.
These finite checks are not a guarantee that every future failure is impossible.

- The normal supported desktop is GNOME46 on X11; no full Wayland backend.
- No browser/editor extension is required. The GNOME layout bridge is required.
- Automatic Tab correction requires a fully portable clipboard snapshot. Private
  Chromium targets such as `chromium/x-source-url` are not silently discarded:
  correction is refused, clipboard retained, and the original Tab is delivered.
- Compose/dead-key/AltGr input and arbitrary editor callback atomicity are not
  promised. Unknown focus, selection, clipboard or delivery outcomes fail closed.
- Current Chrome can report an empty accessibility range for a visible selection
  containing non-BMP emoji. Punto refuses that inconsistent selection instead of
  treating cached PRIMARY as permission to edit. Select text with a valid
  accessibility range to continue; no service restart is required.
- The current host run is software-pipeline validation, not physical-device
  qualification or a new long-duration idle soak. Historical soak evidence is
  identified separately in RESTORATION.md.
