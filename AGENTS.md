# AGENTS.md — GTC Ventmachine (`gtc_ventmachine`)

Интеграция **`gtc_ventmachine`** (*GTC Ventmachine*) обеспечивает управление приточными и приточно-вытяжными вентиляционными установками **Ventmachine** с контроллерами **GTC (Syberia 5 / Оазис v.5)** по протоколу **Modbus TCP** (через встроенный интерфейс Ethernet контроллера либо внешний преобразователь интерфейсов *RS-485 ↔ Wi-Fi / Ethernet*: *Promodem WiFi-485*, *Elfin E11/EW11*).

Интеграция включена в официальный каталог **Home Assistant Marketplace / HACS Default** ([hacs/default#14331](https://github.com/hacs/default/pull/14331)). Поддерживаемые версии ядра: **Home Assistant `2025.8+` и `2026.x+`**.

---

## 1. Архитектура и структура модулей

| Путь | Назначение |
|---|---|
| `custom_components/gtc_ventmachine/__init__.py` | Инициализация `GTCVentHub`, чтение параметров оборудования при запуске, фоновая задача опроса `dynamic_poll`, освобождение ресурсов по событию `EVENT_HOMEASSISTANT_STOP` |
| `custom_components/gtc_ventmachine/hub.py` | Транспортный уровень Modbus TCP (`GTCVentHub`): синхронизация через `asyncio.Lock`, выполнение сокетных операций в `asyncio.to_thread`, сборка кадров MBAP/PDU, пороговая фильтрация сбоев связи и запись регистров |
| `custom_components/gtc_ventmachine/const.py` | Константы домена и 0-based адресация регистров контроллера «Оазис v.5» (`адрес_на_шине = адрес_из_спецификации - 1`) |
| `custom_components/gtc_ventmachine/entity.py` | Базовый класс `GTCBaseEntity`: подписка на уведомления `GTCVentHub`, свойство доступности `available -> hub.online` и метаданные устройства |
| `custom_components/gtc_ventmachine/climate.py` | Сущность термостата `GTCClimate` (`HEAT`/`OFF`, диапазон `5.0..30.0 °C`, шаг `0.5 °C`, скорости `1..10`, контракт `native_*` `HA 2026.11+` с обратной совместимостью для `2025.8+`) |
| `custom_components/gtc_ventmachine/fan.py` | Сущность вентилятора `GTCFan` (ступени `1..10` / `10..100%`, автоматическая подача команды включения при установке скорости) |
| `custom_components/gtc_ventmachine/number.py` | Числовые уставки `GTCTempTarget` (рег. `31`), `GTCSupplySpeed` (рег. `32`) и `GTCExhaustSpeed` (рег. `33`, по умолчанию отключены в реестре сущностей) |
| `custom_components/gtc_ventmachine/select.py` | Сущность выбора периода опроса `GTCPollIntervalSelect` (`RestoreEntity`, диапазон `2..10` с, постоянная доступность `available = True`) |
| `custom_components/gtc_ventmachine/sensor.py` | Измерительные датчики (`GTCSensor`) и диагностические текстовые индикаторы технологических этапов (`GTCProcessSensor`) |
| `custom_components/gtc_ventmachine/binary_sensor.py` | 21 бинарный датчик аварийных состояний и неисправностей (`GTCErrorSensor`, `BinarySensorDeviceClass.PROBLEM`) |
| `custom_components/gtc_ventmachine/config_flow.py` | Потоки конфигурации `GTCConfigFlow` и настройки параметров `GTCOptionsFlowHandler` (`host`, `port`, `slave_id`) |
| `custom_components/gtc_ventmachine/strings.json`, `translations/{en,ru}.json` | Ресурсы локализации (требуется полное совпадение структуры ключей во всех трёх файлах) |
| `tests/test_gtc_ventmachine.py` | Модульные тесты транспорта `GTCVentHub`, пороговой обработки таймаутов, контракта `GTCClimate` и целостности метаданных |

---

## 2. Аппаратные и архитектурные ограничения

1. **Короткоживущее одиночное TCP-соединение:** Сетевой стек встроенного контроллера GTC обслуживает **только одно активное TCP-соединение** и прекращает отвечать при постоянном удержании открытого сокета. Каждый цикл чтения (`_fetch_sync`) и записи (`_write_sync`) должен открывать соединение в контекстном менеджере `with self._open_socket(...) as s:` (с опцией `TCP_NODELAY`) и закрывать его сразу после завершения обмена.
2. **Фиксированный `Transaction ID = 0x0000`:** Ранние версии встроенного ПО контроллеров GTC (`0.95`, `0.102`) не обрабатывают кадры Modbus TCP с ненулевым идентификатором транзакции. Первые 2 байта заголовка MBAP всегда должны иметь значение `0x0000`.
3. **Раздельное чтение несмежных диапазонов регистров (`poll_map`):** Запрещено объединять несмежные группы регистров `(2, 13)`, `(25, 6)`, `(57, 2)`, `(69, 2)`, `(81, 2)` в единый запрос функции `0x04` — обращение к неиспользуемым промежуточным адресам вызывает исключение Modbus `0x02 (Illegal Data Address)` и прерывает чтение блока. Между запросами должна выдерживаться пауза `INTER_FRAME_DELAY = 0.03` с для корректной работы полудуплексных шлюзов RS-485.
4. **Двухэтапная команда останова (`HR_POWER_DEV = 2`):** Штатное выключение установки с выполнением цикла продувки нагревателя и закрытия воздушной заслонки в `async_set_power(False)` реализуется последовательной записью значения `1`, выдержкой `0.4` с и записью значения `0`.
5. **Отсутствие блокирующих вызовов в цикле событий (`Event Loop`):** Весь синхронный сетевой ввод-вывод выполняется исключительно через `await asyncio.to_thread(...)` под защитой `self._lock = asyncio.Lock()`. Во всех модулях платформ устанавливается константа `PARALLEL_UPDATES = 1`.
6. **Неизменность идентификаторов `unique_id` (обратная совместимость):** Установленные значения `unique_id` всех сущностей и идентификатор устройства `identifiers={(DOMAIN, "gtc_syberia")}` задействованы в пользовательских панелях управления Home Assistant, внешних экосистемных интеграциях (HomeKit, Яндекс Умный Дом) и сценариях автоматизации (Blueprint). Изменение существующих `unique_id` без реализации автоматической миграции реестра сущностей (`entity_registry`) запрещено.
7. **Графические ресурсы и локализация:** Файлы `icon.png` (`256×256`) и `icon@2x.png` (`512×512`) размещаются исключительно в каталоге `custom_components/gtc_ventmachine/brand/` без дублирования в корневом каталоге интеграции. Набор ключей в `strings.json`, `translations/en.json` и `translations/ru.json` должен быть идентичным.

---

## 3. Порядок верификации и выпуска версий

```sh
/opt/homebrew/bin/python3.13 -m py_compile custom_components/gtc_ventmachine/*.py tests/*.py
/opt/homebrew/bin/python3.13 -m unittest discover -s tests -v
```

- Имена Git-тегов и поле `"version"` в `manifest.json` формируются **без префикса `v`**: стабильные релизы — `X.Y.Z`, предварительные версии — `X.Y.ZbN` (`prerelease: true`, `make_latest: false`).
- Перед созданием тега необходимо отправить коммит в ветку `main` (`origin` и `forgejo`) и убедиться в успешном завершении всех задач CI **`Validate` (`Hassfest` + `HACS Validation` + `Unit Tests & Translations`)**.
- Каждый выпуск должен содержать прикреплённый архив **`gtc_ventmachine.zip`**, сформированный из содержимого каталога `custom_components/gtc_ventmachine/`.
