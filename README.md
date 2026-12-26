# autoFlask (Русский)

Нажимает клавиши зелий (1 / 2) в Path of Exile 2, когда HP или MP опускается ниже заданного порога.

### Что нового в v3.3.0
- HP и MP теперь читаются из памяти игры через Life component — по схеме POE2Radar: AOB -> GameState -> AreaInstance -> локальный игрок -> Life.
- Offset’ы внутри Life component самоисцеляются после небольших сдвигов расположения пулов; если память недоступна, работает прежний OCR-fallback.
- Для чтения памяти может потребоваться запуск от администратора. Само чтение не добавляет ToS-риск: риск даёт автоматические нажатия клавиш.

### Что нового в v3.2.6
- Качество кода: удалено мёртвое вычисление уверенности в OCR; насос событий устойчив к битым событиям (раньше одно исключение замораживало обновление статуса навсегда); кнопка KILL теперь следует за состоянием логики при перезагрузке конфига; палитра меню — через константы; docstring модуля очищен от чейнджлога.
- Исправлено деление на нуле при OCR-мусоре вида «0/0» — такие чтения теперь отбрасываются.
- В обычном поведении изменений нет.

### Что нового в v3.2.5
- Мгновенная реакция на резкий обвал: если чтение формата «число/число» оказывается на 25 и более процентных пунктов ниже порога — зелье нажимается с первого же чтения, не дожидаясь «Подтв. чтений». Ожидание подтверждений осталось только для пограничных значений и шумовых чтений без слэша (потеря цифр), чтобы не возвращать ложные нажатия.
- Ускорено распознавание MP: уверенность считается только по цифрам — слова «Mana»/«Health» рядом с числами больше не опускают её ниже порога и не вызывают лишний повторный прогон распознавания (тики MP стали вдвое быстрее).
- Повторный прогон распознавания (psm 6) выполняется только когда первый не сработал, а не при каждой низкой уверенности.
- Интервал проверки по умолчанию 0.15 с (было 0.25); минимальная пауза цикла 0.02 с. Задержка «упало HP → нажатие» сократилась примерно вдвое.

### Что нового в v3.2.4
- Исправлено чтение HP ≥ 1000: игра печатает тысячи через пробел («1 059/1 059»), из-за чего распознавание давало «1059/1 059» и значение не собиралось — HP показывалось как «--» и зелье не тратилось. Парсер теперь собирает числа из групп цифр (группа справа — ровно 3 цифры), понимает nbsp-разделитель и не путает ward («30 789/789») с разделителями разрядов («30 1 059/1 059»).

### Что нового в v3.2.3
- Фильтр «стабильности текущего значения» из v3.2.2 убран полностью: при шуме распознавания (300 ↔ 30) он блокировал реальный обвал HP намертво — процент «застревал» на последнем высоком значении, зелье не тратилось. Остался фильтр стабильности максимума (знаменателя).
- Одиночный шум (980 → 9 → 980) гасится подтверждением чтений: следующее чтение выше порога сбрасывает счётчик. Если повторный шум даст ложные нажатия — подними «Подтв. чтений» до 3 или откалибруй ROI; фильтр текущего значения не возвращать.
- Одиночный пропуск распознавания больше не сбрасывает серию подтверждений; сброс — только после длительной серии пропусков (загрузка, переход).
- Низкое HP с потерянным слэшем («50 980») распознаётся: прежний порог по отношению чисел отбрасывал именно такие чтения.
- Исправлен выбор монитора: если mss не видит второй экран, берётся первый физический, а не зашитый 2560x1440.
- Исправлен spec сборки: exe теперь включает все библиотеки Tesseract (прежний spec без DLL собирал нерабочий exe).

### Что нового в v3.2.2
- HP больше не «скачет» и зелье не тратится впустую на полном баке: резкий скачок текущего числа при неизменном максимуме (980 -> 9 -> 980) распознаётся как шум распознавания и не считается уроном.
- Чтение без слэша («9 980») с разницей чисел на порядок больше больше не принимается за жизнь/максимум.
- Реальный обвал HP по-прежнему срабатывает (задержка на один тик, 0.25 с).

### Что нового в v3.2.1
- Мана (MP) снова читается: фильтр уверенности распознавания больше не отбрасывает верное чтение цифр.

### Что нового в v3.2.0
- Цифры распознаются по цветовой сегментации: цветной орб больше не путается с текстом.
- Уверенность распознавания видна в Debug-панели; «Вид» - «Сохранить ROI-снимок» сохраняет кадр и маску для калибровки.

### Что нового в v3.1.4
- Точнее распознавание: белое поле вокруг ROI — tesseract больше не режет цифру у края зоны.

### Что нового в v3.1.3
- HP читается верно, когда слева в зоне стоит щит/ward: парсер берёт правое число/число, склейка «30»+«789» убрана.

### Что нового в v3.1.2
- HP больше не застревает после первого чтения: фильтр максимума адаптируется к шуму OCR.
- Меньше промахов в цифрах (шумоподавление + авто-порог бинаризации); счётчик HP не улетает за 200%.

### Что нового в v3.1.1
- HP / MP логируются стабильнее: детектор HUD не дёргается на одиночных пропавших кадрах (пауза только после трёх подряд).

### Что нового в v3.1
- Тёмная тема Maelstrom: баннер, статус-полоса, зоны HP / MP с живыми полосами порога.
- Кнопки СТАРТ / СТОП / KILL с подсветкой; журнал и окно Debug - в едином стиле.

### Что делает
- Читает HP и MP из памяти игры; OCR используется как fallback.
- Когда HP или MP падает ниже порога - нажимает нужную клавишу зелья.
- Работает на активном мониторе, при любом разрешении.

### Как пользоваться
1. Запусти `autoFlask.exe`.
2. Задай порог (%) и клавишу (1 или 2) для HP и для MP.
3. Нажми **START**.
4. **F8** - аварийный выключатель (останавливает всё).

### Настройки
- **Threshold** - при каком % срабатывает зелье.
- **Key** - какую клавишу нажимать (1 или 2).
- **Check interval** - как часто проверяется экран (секунды). Меньше = быстрее реакция, больше нагрузка на CPU.
- **Confirm reads** - сколько раз подряд должно быть замечено низкое значение перед нажатием. 1 = мгновенно.
- **Cooldown** - минимальная пауза между нажатиями зелья (секунды). 0 = без паузы.
- **Debug view** - открывает окно, показывающее что программа видит на экране.
- **File menu** - сохранение / загрузка настроек.

### Примечания
- При недоступной памяти OCR-fallback во время загрузочных экранов паузится; чтение из памяти работает независимо от OCR.
- Если HP или MP выше максимума (переполнение) - зелье не тратится.
- Настройки сохраняются в `config.json` рядом с программой.

---

# autoFlask (English)

Presses your flask keys (1 / 2) in Path of Exile 2 when HP or MP drops below a threshold you set.

### What's new in v3.3.0
- HP and MP are now read from the game memory through the Life component, following POE2Radar: AOB -> GameState -> AreaInstance -> local player -> Life.
- Vital offsets inside the Life component self-heal after small layout shifts; if memory reading is unavailable, the previous OCR fallback is used.
- Memory reading may require running as administrator. Reading itself adds no ToS risk: the risk comes from automatic key presses.

### What's new in v3.2.6
- Code-quality pass: removed a dead confidence computation in OCR; the event pump now survives malformed events (previously one exception froze status updates for good); the KILL button follows the logic state on config reload; menu palette uses constants; module docstring cleaned of the changelog.
- Fixed a division by zero on OCR garbage like "0/0" — such reads are now discarded.
- No behavior changes in normal operation.

### What's new in v3.2.5
- Instant reaction to hard crashes: a "num/num" reading that lands 25+ percentage points below the threshold presses the flask on the very first read, without waiting for "Confirm reads". Confirmation is kept only for borderline values and slash-less noise readings (lost digits), so false presses do not come back.
- Faster MP recognition: confidence is computed over digits only — the "Mana"/"Health" words next to the numbers no longer drag it below the gate and no longer trigger an extra recognition pass (MP ticks are ~2x faster).
- The second recognition pass (psm 6) runs only when the first one failed to parse, not on every low confidence.
- Default check interval 0.15 s (was 0.25); minimum loop pause 0.02 s. The "HP dropped -> press" latency is roughly halved.

### What's new in v3.2.4
- Fixed HP reading at >= 1000: the game prints thousands separated by a space ("1 059/1 059"), so recognition produced "1059/1 059" and the value never assembled — HP showed "--" and the flask never fired. The parser now builds numbers from digit groups (the right group is exactly 3 digits), handles nbsp separators, and tells ward numbers ("30 789/789") apart from digit separators ("30 1 059/1 059").

### What's new in v3.2.3
- The current-value stability filter from v3.2.2 is removed entirely: with recognition noise (300 <-> 30) it blocked a real HP crash forever — the percentage "froze" at the last high value and the flask never fired. Only the max (denominator) stability filter remains.
- Transient noise (980 -> 9 -> 980) is suppressed by confirm reads: the next above-threshold reading resets the streak. If repeated noise causes false presses, raise "Confirm reads" to 3 or recalibrate the ROI; do not bring the current-value filter back.
- A single recognition miss no longer resets the confirmation streak; the streak resets only after a long run of misses (loading, transitions).
- Low HP with a lost slash ("50 980") is recognized: the old group-ratio gate discarded exactly those readings.
- Monitor pick fixed: if mss does not see a second screen, the first physical monitor is used instead of a hardcoded 2560x1440.
- Build spec fixed: the exe now bundles all Tesseract libraries (the old spec without DLLs produced a broken exe).

### What's new in v3.2.2
- HP no longer "jitters" and no flask is wasted at full: a sharp jump of the current value with a stable max (980 -> 9 -> 980) is treated as recognition noise, not damage.
- A slash-less reading ("9 980") whose numbers differ by more than an order of magnitude is no longer accepted as current/max.
- A real HP crash still triggers (one-tick delay, 0.25 s).

### What's new in v3.2.1
- MP reads again: the recognition confidence gate no longer discards correct digit readings.

### What's new in v3.2.0
- Digits are recognised via colour segmentation: the coloured orb no longer mixes up with text.
- Recognition confidence is shown in the debug view; View - Save ROI snapshot saves the frame and mask for calibration.

### What's new in v3.1.4
- Sharper recognition: white padding around the ROI so tesseract no longer clips a digit at the region edge.

### What's new in v3.1.3
- HP reads correctly when a shield/ward sits to the left in the region: the parser takes the rightmost num/num, killing the «30»+«789» merge.

### What's new in v3.1.2
- HP no longer gets stuck after the first reading: the max-value filter adapts to OCR noise.
- Fewer digit misreads (denoise + adaptive binarization); the HP counter no longer jumps past 200%.

### What's new in v3.1.1
- Steadier HP / MP logging: the HUD detector no longer flaps on single dropped frames (pause only after three in a row).

### What's new in v3.1
- Maelstrom dark theme: banner, status strip, HP / MP zones with live threshold bars.
- START / STOP / KILL buttons with hover highlight; log and debug view restyled.

### What it does
- Reads HP and MP from the game memory; OCR is used as a fallback.
- When HP or MP falls below your threshold, it presses the matching flask key.
- Works on the active monitor, any resolution.

### How to use
1. Run `autoFlask.exe`.
2. Set the threshold (%) and the key (1 or 2) for HP and for MP.
3. Press **START**.
4. **F8** toggles the kill-switch (pauses everything).

### Settings
- **Threshold** - at what % the flask fires.
- **Key** - which key to press (1 or 2).
- **Check interval** - how often the screen is checked (seconds). Lower = faster reaction, higher CPU.
- **Confirm reads** - how many times in a row it must see the low value before pressing. 1 = instant.
- **Cooldown** - minimum pause between flask presses (seconds). 0 = no pause.
- **Debug view** - opens a window showing what the program sees on screen.
- **File menu** - save / load your settings.

### Notes
- If memory reading is unavailable, the OCR fallback pauses during loading screens; memory reading works independently of OCR.
- If HP or MP goes above its maximum (overflow), the flask is not wasted.
- Settings are saved to `config.json` next to the program.
