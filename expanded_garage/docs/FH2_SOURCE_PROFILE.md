# Профиль источника Forza Horizon 2 (фаза 0, 2026-12-02)

Только чтение. В игру ничего не ставилось. Существующий код конвертера не менялся. Общий с FM5 модуль —
`expanded_garage/grub10.py`; про формат моделей подробно в `FM5_SOURCE_PROFILE.md`: у FH2 он такой же.

**Вывод: FH2 идёт профилем поверх пути `import-fm6`, своего декодера моделей не нужно.** Входной шаг тот же:
`grub10.lift`. Поверх него нужны:
- три читателя данных другой версии: `physicsdefinition` v20, `lights.bin` v1, строки `LSB2`;
- раскладка FH4-образной установки (`stripped/`) и соответствие шин `offroad`/`truck`.

Проба `import-fm6` с прослойкой дошла на Giulietta до света, пройдя:
- машину сравнения;
- каталог;
- материалы;
- перестройку руля;
- коллизию (на подставленных данных FM6).

Источник: `F:\Forza_Folder\Forza Horizon 2\forzahorizon2\Mount\media`. Дополнение Fast & Furious — отдельная установка
`…\fastandfurious\Mount\media` (своя база на 54 машины), `stormisland` — только трассы. Машины: ALF_Giulietta_11 (та же
в FM5 и FM6), JEE_Wagoneer_91, TES_ModelS_14 (EV), NIS_SkylineFF_99 (Fast & Furious).

## Сравнение с FM6

| Что | FH2 | FM6 | Что делать |
|---|---|---|---|
| Раскладка | как FH4: `stripped/gamedbRC.slt`, `stripped/stringtables/EN.zip` | `db/GameDB.slt`, `stringtables/EN.zip` | профиль `fh2.Source` (`fm6.Source` сейчас: «FM6 mounted GameDB not found») |
| Контейнер, блоки, вершины | Grub 1.0; `Mesh 1.7`, `Modl 1.1`, `Skel 0.0`; вершины `float3`/`half4`, как FM5 | Grub 1.1, форматы FM6 | `grub10.lift` (готово, проверено на 3 машинах: 796 файлов, 8261 Mesh, позиции ≤ 30 мкм, нормали ≤ 2·10⁻⁵) |
| Мост FM6 → FH4 | на перекодированных файлах: Giulietta 90, Wagoneer 90, Model S 109 моделей → `Mesh 1.9`, раскладки FH4 (мост сам добавляет `TEXCOORD4`, `COLOR0`); Carbin → сцена FH4 | — | — |
| Текстуры | `TXCB 2.0`, `TXCH` 35 байт; 23 текстуры Giulietta побайтно равны FM5 | те же | без изменений |
| Материалы, шейдеры | у каждой машины свои `.vso`/`.pso`/`.shaderbin` (130–390 файлов) и локальные `materials/interiorengine/*` (приборка `int_gauges`, `int_symbols_emissive`) | шейдеры в библиотеке | в пробе `Materials.patch_bundle` прошёл; локальные шейдеры FH4 не нужны (MTPR переводится на нативные) |
| Анимации | GR2 Granny LE32 v7, GSF у всех; 20–37 клипов, у 15 машин трафика 2–3 | тот же формат | как FM6; руль перестраивается (`fm6_motion.rebase_skeleton` прошёл) |
| Свет | **`lights.bin` v1** (у FM6 v2) + свой `lightpresets.bin` в архиве каждой машины; в библиотеке `DefaultLightControllers.xml` | `lights.bin` v2, общий `lightpresets.bin` | **новое**: читатель v1 (`fm7_assets.source_lights`: «Expected FM7 Lights.bin v2») |
| Коллизия | **`physicsdefinition` v20**, 2660–3140 байт | v13, 1228 байт | **новое**: читатель v20 (`fm7_assets.collision` знает v13/v14) |
| База | SQLite без шифрования, 288 таблиц, `Data_Car` 134 колонки: +`IsOpenCockpit`, `IsCameraCollidable`, `UseBoxCameraCollision`, `Lat*/Long*Scalar*` (масштабы шин Horizon), нет `RoofMaterial`. В FH4 нет `Data_Engine.FuelBurnPerHorsepowerHour`, `List_UpgradeDrivetrainTransmission.GearRatio9/10`, `List_Wheels.MassLevel`, шести полей `CarExceptions` | 228 таблиц | дефолты этих полей в `fm7_catalogue.target_fields` (в пробе — медиана FH4) |
| Шины | составы `touring` … `maxperformance`, `dotcompetition` + **`offroad` у всех 353 машин** (апгрейд «внедорожные») и `truck` | — | соответствие в `fm7_catalogue.TIRE_FAMILIES` (в пробе `offroad → allterrain`, `truck → modernlowperformance`) |
| Строки | `LSB2` little-endian, как FM5 | свой формат | читатель (общий с FM5) |
| Звук | `audio/fmodanthem/durango/PG_<car>.bank` (RIFF/FSB5, XMA2, как FM6) у 89 из 93 недостающих (нет у Transit, BoxTruck, BUS, Yaris — трафик); `audio/cars/<car>.xml` у 208 машин; `CarEngineEventMapping.xml` нет | `audio/fmod/durango/<car>.bank` + карта | банк по `PG_` + имени машины; событие — имя машины |
| Миниатюры | `ui/textures/Thumbnails.zip` нет | есть | искать миниатюры в `UI.zip` или снимать свои |
| DLC | машины DLC в основной базе (354); Fast & Furious — отдельная база и папка `cars` (2 новые модели) | в базе | второй корень источника |

## Проба `import-fm6` (прослойка `probe_durango2.py`, конвертер не менялся)

Прослойка:
- подаёт файлы через `grub10.lift`;
- берёт `stripped/` для базы и строк;
- заглушает строки `LSB2`;
- даёт медианы FH4 для полей без соответствия;
- задаёт соответствие шин `offroad`/`truck`.

`EXPANDED_GARAGE_GRANNY_TOOLS` указывает на `C:\Forza_Research\.scratch\phase7\toolchain\blendergranny`.

| Машина | Дошла до | Остановка |
|---|---|---|
| JEE_Wagoneer_91 | каталог | `No FH4 equivalent for 9_Offroad` (до соответствия шин) |
| ALF_Giulietta_11 | машина сравнения (Civic Type R 97 из FH2: 1998 мешей), каталог, материалы, руль | `physicsdefinition` v20 |
| ALF_Giulietta_11 + v13 той же машины из FM6 | коллизия | `lights.bin` v1 |
| ALF_Giulietta_11 + `lights.bin` v2 из FM6 | свет | `Unclassified FM6 deprecated light emitter` — это уже про подставленный файл FM6, не про FH2 |

Дальше пробу не вёл: следующие шаги требуют настоящих читателей v20 и v1, а не подстановки. До `offline-staged` не
дошла ни одна машина.

## Что нужно для `import-fh2` (по порядку)

1. Профиль `fh2.Source` поверх `fm6.Source`: раскладка `stripped/`, `grub10.lift`, банки `PG_*`, второй корень
   Fast & Furious.
2. Читатель `physicsdefinition` v20 → оболочка FH4 v27 (сравнить с v13 той же машины FM5/FM6: Giulietta, Civic).
3. Читатель `lights.bin` v1 и `lightpresets.bin` машины (сравнительная пара: пакеты Zephyr FM6 → FH2 меняют v2 на v1).
4. Строки `LSB2` little-endian (общий с FM5).
5. Каталог: шины `offroad`, `truck`; дефолты полей FH4 без источника.
6. Миниатюры.
7. Решить судьбу 15 машин трафика (2–3 клипа, у 4 нет звука) и 34 особых версий, уже имеющихся в FH4 (`COVERAGE_AUDIT.md`).

По правилу владельца FH2 — источник для 68 моделей, из них 19 есть только в FH2. Поэтому FH2 важнее FM5: 25 моделей,
и для них ещё нужен донор света.
