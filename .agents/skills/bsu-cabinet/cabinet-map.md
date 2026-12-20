# Карта портала `teacher-cabinet.bsu.by` (все 5 разделов)

Снято и проверено на живом портале (версия приложения `6.76`, ASP.NET MVC).
Все API-действия — `POST /<action>` с `Content-Type: application/json; charset=utf-8` (`SendModel` / `Send`).
Ответ `"NotAuthorize"` или редирект на `/Login`, `/ErrorAccess`, `/TimeOut/*` означает истёкшую сессию.

---

## Как читать выгрузки и проверять запись (CLI v0.3.0)

В `bsu-dump html <файл>` бери готовый объект верхнего уровня для нужной страницы. `null` означает, что модуль не распознан, а не что данных нет.

| Объект | Что сверять |
|---|---|
| `personal_plan` | `id_emp_staff`, `status_plan`, строки и итоги `tbl_0`, `tbl_10`, `tbl_20`, сводку `tbl_30` и списки `tbl_2`…`tbl_5`. В семестре факт по строке — `rows[].Result`, по итоговой ячейке — `report_targets[].value`. |
| `rating` | `id_emp`, `rate_uch_year`, `sections` (в том числе `locked`, `submit`, `items`), `section_totals` и `grand_total`. |
| `card_one` | `id_emp_staff`, дисциплины `courses`, примечания `remarks` и полные строки `tables`. Сначала проверь `present_statuses` и `unclassified_rows` (раздел 5). |

В `bsu-dump xlsx <книга.xlsx> [--sheet <лист>]` сверяй `sheets` со списком `formula_without_cached_value` (`sheet`, `row`, `col`, `cell`, `formula`), даже если строка не попала в `sheets`. В список входят формулы, у которых в XML нет элемента `<v>` либо он пуст (`<v />` или только пробелы) при числовом типе `t="n"` или типе по умолчанию. Это **не ноль**: до пересчёта и сохранения книги останови перенос зависимых полей. Пустая строка (`t="str"` с `<v/>`) и ноль (`<v>0</v>`) считаются сохранёнными результатами.

### Перед `bsu-http post` и после него

- Для записи обязательны подтверждение владельца и `--apply`. В CLI предварительная проверка включена по умолчанию (`preflight=True`). Маршрут действия нормализуется так же, как для отправки: регистр и крайние `/` не меняют проверку. Запросы с параметрами (`?`), фрагментами (`#`), обратной косой чертой или сегментом `..` отклоняются до отправки.
- Для `CardOneSave`, `CardOneSaveRemark` и правок ИП укажи `--verify-get /Teacher/CardOne/<IdEmpStaff>` или `--verify-get /Teacher/PersonalPlan/<IdEmpStaff>` соответственно, **без** `#<Key>`. Без флага берётся страница того же модуля без суффикса должности. Другой модуль или посторонний путь в `--verify-get` блокирует запись. Для обоих чтений используется один путь: `GET → POST → GET`.
- До записи CLI сверяет модуль, выбранную должность (`id_emp_staff` должен совпасть с указанным в пути) и цель: дисциплину `Key` либо редактируемую строку/ячейку ИП. Нет страницы модуля (`pre_card=None` или `pre_plan=None`), должность подменена, ключ чужой или неоднозначный — **код 2, без POST**, даже с `--allow-cardone-delete` или `--allow-locked-plan`.
- Только после этой сверки `--allow-cardone-delete` допускает потерю строк или непроверенное состояние таблицы, а `--allow-locked-plan` — закрытый или неизвестный `StatusPlan`. Они не отменяют проверку схемы карточки или дат ИП. `RatingPTS/DataInputStatus` с `table=3` заблокирован: `--allow-head-section` предназначен только для раздела заведующего кафедрой. Не применяй исключения без отдельного согласования.
- `--no-preflight` оставляет прежнее поведение `POST → GET` с произвольным `--verify-get` (как `preflight=False` по умолчанию в Python API). Это отключает предварительные проверки, но не требование `--apply`, аудит и перечитывание. Не используй его для обхода блокировки.

В ответе проверь `readback_diff`, а не только `response`:

- **ИП:** `status_plan`, `row_counts`, при правке на месте — `target_key`, а для `Result_A` и `Result_B` также `semestr`. `matched: true` означает, что проверенные поля совпали с запросом, `false` — есть расхождение, `null` — цель или значение нельзя однозначно проверить. При `baseline_available: true` доступны `status_plan_before`, `row_deltas` и для правки на месте — `changed_fields`.
- **КАР:** `key`, `status`, `rows_after` для занятий или `key`, `remark_after` для примечания. При `baseline_available: true` сверь также `rows_before` и `delta` либо `remark_before` и `changed` соответственно.
- **Рейтинг:** итоги, `rate_uch_year`, `locked_sections`, а при сохранении известного критерия — `key`, `value_after` и `anno_after`.

Без исходных данных не считай разницу нулевой. Если при перечитывании модуль не найден, `readback_diff: null` не подтверждает запись. При смене должности после POST вместе с `null` вернётся `readback_staff_mismatch: true`. Остановись и проверь страницу, не повторяй запись вслепую.

---

## 0. Аутентификация и сессия

| Шаг | Метод и URL | Тело / Ответ |
|---|---|---|
| Инициализация сессии | `GET /Login` | Выдаёт `ASP.NET_SessionId` |
| Проверка логина/пароля | `POST /Login` | `{"UserName": "<login>", "Password": "<pwd>", "TFA": false}` → `{"Status": "SMS", "Title": "<last2digits>"}` или `{"Status": "GO"}` *(шлюз SMS может отвечать 20–40 с, таймаут >= 60 с)* |
| Подтверждение SMS | `POST /Sms/<4digits>` | Тело `{}` → `{"Status": "OK"}` |
| Проверка живой сессии | `GET /PersonalCabinet` | `200 OK` без редиректа на `/Login` или `/ErrorAccess` |
| Продление сессии | `POST /SessionReLoad` | Read-only heartbeat (`{"Status": "OK"}`) |

> Первый вход — `bsu-auth setup`. Повторный вход с сохранённым паролем — `bsu-auth login`.

---

## 1. Учебная нагрузка — Индивидуальный план (`/Teacher/PersonalPlan`)

- **Выбор должности:** `<select id="IdEmpStaff">` → переход `/Teacher/PersonalPlan/<IdEmpStaff>`.
- **Статус плана (`window.StatusPlan`):**
  - `0` — заполнение плана *(редактирование открыто)*
  - `1` — план на проверке *(только чтение)*
  - `2` — план утверждён / заполнение отчёта
  - `3` — план отклонён *(редактирование открыто)*
  - `4` — отчёт на проверке, `5` — отчёт утверждён, `6` — отчёт отклонён.
- **Вкладки (`div[tb]`):** `tbl-0` осень, `tbl-10` весна, `tbl-20` в течение года, `tbl-30` итого, `tbl-2` методработа, `tbl-3` НИР, `tbl-4` советы/комиссии, `tbl-5` идеологическая и воспитательная работа, `tbl-history` история.

| Действие | Endpoint (`POST`) | JSON-схема | Тип |
|---|---|---|---|
| Сводка «Итого» | `Teacher/PersonalPlanTable4/0` | `{}` → `{Title: "<html>"}` | Read-only |
| Справочник факультета | `Teacher/PersonalPlanSelectFaculty` | `{"Faculty": "<id>"}` → `{Title: "<option> спец.", obj: "<option> дисц."}` | Read-only |
| Excel-выгрузка | `Teacher/PersonalPlanExcel/0` | `{}` | Read-only |
| Добавить семестровую строку | `Teacher/PersonalPlanMainAdd` | `{"Faculty","Disp","Spec","Semestr":0\|1,"FacultyText","DispText","SpecText"}` → `{obj:{Key}}` | **Write** |
| Сохранить семестровую строку | `Teacher/PersonalPlanMainSave` | `{"Key","Curs","FormEducation":0\|1,"CountLine","CountGroups","CountGroupsSub","CountStudent_lecture","CountStudent_practical","CountStudent_laboratory","CountStudentAlien","Clock_lecture_a","Clock_lecture_b","Clock_practical_a","Clock_practical_b","Clock_laboratory_a","Clock_laboratory_b","Clock_ucr_a","Clock_ucr_b","Collocvium","Help_now","Help_personal","Help_group","Check_control","Exam","Credit","Description"}` | **Write** |
| Сохранить годовой вид (`tbl-20`) | `Teacher/PersonalPlanMainSaveAll_Plan` | `{"Key": "<vl строки>", "Value": <число>}` *(ключи `vl`: `r-ucheba`, `r=proisvodstvo`, `r-kursov`, `r-diplom`, `r-magistr`, `r-aspirant`, `resenzii`, `gek`, `vartios`)* | **Write** |
| Полная правка годового вида | `Teacher/PersonalPlanMainSaveAll` | `{"Key","Faculty","FacultyText","FormEducation","Spec","SpecText","Curs","CountLine","CountGroups","CountGroupsSub","CountStudent","CountStudentAlien","Value","ValueResult","Description"}` | **Write** |
| Факт по строке семестра (`tbl-0` или `tbl-10`) | `Teacher/PersonalPlanMainSaveResult_A` | `{"Key": "<tr key>", "Semestr": 0, "Result": <число>}` | **Write** |
| Факт по ячейке итога `.res-b` | `Teacher/PersonalPlanMainSaveResult_B` | `{"Key": "<td kv>", "Semestr": 0\|1, "Result": <число>}` | **Write** |
| Факт по годовому виду (`tbl-20`) | `Teacher/PersonalPlanMainSaveAllResult` | `{"Key": "<tr vl>", "ValueResult": <число>}` | **Write** |
| Отправить план/отчёт на проверку | `Teacher/PersonalPlanChangeStatus/<st>` | `st = 1` (план на проверку), `st = 4` (отчёт на проверку); тело `{}` | **Write (отдельное подтверждение!)** |

**План и отчёт — разные режимы.** До POST клиент проверяет `StatusPlan`: для правок плана допустимы `0` и `3`, для трёх записей факта — `2` и `6`. Неизвестный статус блокирует правку. Отдельная команда смены статуса `PersonalPlanChangeStatus/*` под эту проверку не попадает. Для `PersonalPlanSaveTable` непустые `DtStart` и `DtEnd` должны быть существующими календарными датами `dd-mm-yyyy`.

**Как выбрать и перечитать цель отчёта:**

- `Result_A`: `Key` должен однозначно указывать на одну строку среди **обоих** списков `tbl_0.rows` и `tbl_10.rows`. Портал отправляет `Semestr: 0` даже весной. Семестр определяй по найденной таблице, проверяй `Result` из `tr[key] .zone-result`.
- `Result_B`: выбирай `editable: true` в `tbl_0.report_targets` (осень) или `tbl_10.report_targets` (весна). Для ячейки `.res-b td[kv]` бери `Key` из `key` (атрибут `kv`), `Semestr` из `semestr` (`0` или `1`). Сверяй `value` по паре `(Semestr, Key)`: один и тот же `kv` встречается в обоих семестрах.
- `MainSaveAllResult`: найди строку `tbl_20.rows` по `vl == Key` и сверь `ValueResult`, не плановое `Value`.

**Правила сверки ШТ:**
- Сверять 4 итога: осень (`tbl-0`), весна (`tbl-10`), в течение года (`tbl-20`), всего за год (`tbl-30`).
- `CountLine`, `CountGroups`, `CountGroupsSub` — независимые числа из одноимённых колонок ШТ (пусто в полной ШТ → `0`).
- Дифференцированный зачёт за практику → поле `Exam` нужного семестра; руководство практикой/курсовыми/ГЭК → `tbl-20`.

---

## 2. НИР (`tbl-3` в `/Teacher/PersonalPlan`)

- В живой форме `PersonalPlan` вкладка **НИР (`tbl-3`, `Table: 3`)** — единая таблица со столбцами:
  `Название этапов, подробное описание содержания работы и форма отчетности` (`textarea#df23`, до 2000 символов) и опциональные даты `Срок исполнения: Начало / Конец` (`DtStart`, `DtEnd`, формат `dd-mm-yyyy`).
- Отдельной подтаблицы для руководства/участия в НИР магистратуры в HTML портала нет — соответствующие записи добавляются строками в `tbl-3`.

| Действие | Endpoint (`POST`) | JSON-схема |
|---|---|---|
| Добавить запись | `Teacher/PersonalPlanSaveTable` | `{"Table": 3, "Key": "", "Text": "<текст>", "Oper": "add", "DtStart": "", "DtEnd": ""}` → `{obj: {Key, Text, DtStart, DtEnd}}` |
| Изменить запись | `Teacher/PersonalPlanSaveTable` | `{"Table": 3, "Key": "<tr key>", "Text": "<текст>", "Oper": "edit", "DtStart": "", "DtEnd": ""}` |
| Удалить запись | `Teacher/PersonalPlanSaveTable` | `{"Table": 3, "Key": "<tr key>", "Text": "", "Oper": "del", "DtStart": "", "DtEnd": ""}` |

---

## 3. Методработа (`tbl-2`), Советы (`tbl-4`), ИВР (`tbl-5`)

Используют тот же endpoint `POST /Teacher/PersonalPlanSaveTable`:
- **Методработа (`Table: 2`, `#tbl-2`):** поля `Text`, `DtStart`, `DtEnd` (опционально), `Oper: "add" | "edit" | "del"`.
- **Советы, комиссии (`Table: 4`, `#tbl-4`):** поля `Text`, `Oper: "add" | "edit" | "del"` (`DtStart`/`DtEnd` пустые).
- **Идеологическая и воспитательная работа (`Table: 5`, `#tbl-5`):** поля `Text`, `Oper: "add" | "edit" | "del"`.

---

## 4. Рейтинг ППС (`/RatingPTS/DataInput`)

> **Актуально (проверено 2026-12-09):** `/RatingPTS/DataInput` работает и из внешней сети (не только из интранета БГУ).

**Структура разделов (`table.table-pts` с атрибутами `a="<IdEmp>"` и `b="<section>"`):**
- `b=0` — **Раздел I. УиНМР** (Учебная и научно-методическая работа за отчётный учебный год)
  - Примеры ключей (`td.pp-edit[key]`): `1.1.1` лекции, `1.1.2` практ./сем., `1.1.3` лабораторные (`1.3`, ед. «Кол-во часов», цена `1` с корректировкой по доле ставки), `1.4.2` типовые программы, `1.4.3` учебные программы (`4.3`, цена `20`, поле `Anno` = названия дисциплин и ссылки `elib.bsu.by`).
- `b=1` — **Раздел II. НИР** (за отчётный календарный год; ключи `2.*`).
- `b=2` — **Раздел III. ИВР** (за отчётный учебный год; ключи `3.*`).
- `b=4` — **Раздел IV. ОПР** (Организационная и профориентационная работа; ключи `4.*`).
  - **ЦТ / ЦЭ:** пункт `15`, **`key="4.15.1"`** — *«Работа в качестве организатора / педагогического работника на ЦТ / ЦЭ»* (ед. «Кол-во мероприятий», цена `5` баллов).
- `b=3` — Критерии доп. баллов зав. кафедрой (служебный раздел; преподаватель обычно не отправляет без явного указания).
- **Доля ставки:** `<span id="RateUchYear" status="0">0.25</span>` (значения `0.25`, `0.50`, `0.75`, `1.00`).

| Действие | Endpoint (`POST`) | JSON-схема | Тип |
|---|---|---|---|
| Сохранить критерий | `RatingPTS/DataInputSave` | `{"IdEmp": "<attr a>", "Value": "<число или 0\|1>", "Key": "<attr key>", "Anno": "<описание / ссылка>"}` → `{obj: {value, itogo, table, table_value}}` | **Write** |
| Отправить раздел на утверждение | `RatingPTS/DataInputStatus` | `{"table": "<0\|1\|2\|4>", "status": "1", "user": "<attr user>", "remark": ""}` | **Write (отдельно по каждому разделу!)** |
| Изменить долю ставки | `RatingPTS/DataInputSaveRate` | `{"Key": "0.25"\|"0.50"\|"0.75"\|"1.00"}` | **Write** |
| Excel-выгрузка рейтинга | `RatingPTS/DataInputExcel/0` | `{}` | Read-only |

> **Критично:** в Рейтинге ППС кнопка «Отправить на утверждение» находится **отдельно в каждом разделе** (`.pts-event[b=<n>] .pts-event-list span`). После отправки раздела его ячейки переходят из `.pp-edit` в `.pp-no-edit` (редактирование закрывается).

---

## 5. Карточки занятий / КАР (`/Teacher/CardOne[/<IdEmpStaff>]#<Key>`)

- **Дерево дисциплин (`.main-tree div[vl]`):** каждый `vl` = `Key` строки ИП (+ `ALLYEAR` для годовых работ `tbl-20`). Карточка пуста, пока не заполнен ИП.
- **Таблицы `#tbl-<status>` (`status` из `#l_status`):**
  - `0` — Лекции (без поля `group`)
  - `1` — Лабораторные (`group` = числовая группа, подгруппа в `note`)
  - `2` — УСР (`group`, `dt`, `time`, `hours`, `ready`, `dl`, `note`)
  - `3` — Консультации (`statusHelp`: `0` текущие, `1` индивидуальные, `2` групповые перед экзаменом)
  - `4` — Практические и семинарские
  - `5` — Коллоквиумы
  - `6` — Проверка работ (`statusCheck`, `check`, `normTime`, `groupCount`; без поля `time`)
  - `7` — Экзамены и зачёты (`statusExamA`, `statusExamB`, `student`, `groupCount`; без поля `time`)
  - `8` — Контрольная работа (заочная форма)

| Действие | Endpoint (`POST`) | JSON-схема | Тип |
|---|---|---|---|
| Сохранить всю таблицу вида `Status` для дисциплины `Key` | `Teacher/CardOneSave` | `{"Key": "<vl>", "Status": <0..8>, "Items": [{"title","group","groupCount","dt":"dd-mm-yyyy","time":"HH:MM-HH:MM","hours":<float>,"ready":<bool>,"dl":<bool>,"statusHelp","statusCheck","check","statusExamA","statusExamB","student","normTime":<float>,"note"}]}` | **Write (ПЕРЕЗАПИСЫВАЕТ всю таблицу!)** |
| Сохранить примечание к дисциплине | `Teacher/CardOneSaveRemark` | `{"Key": "<vl>", "Remark": "<текст>"}` | **Write** |
| Дублировать прошлогоднюю карточку | `Teacher/CardOneForCopy` | `{"idYear","IdDept","Key","Status"}` | Read/Copy |
| PDF карточки | `Teacher/CardOnePdf` | `{"Key": "<vl>", "Status": 0}` | Read-only |

**`CardOneSave` заменяет весь список для `(Key, Status)`.** Бери `card_one.tables[status][key]` как основу `CardOneSave.Items`, а не видимые столбцы. Ключ `status` в JSON — строка `"0"`…`"8"`, `key` — `vl` дисциплины. В каждой строке все 16 полей из схемы, даже если форма часть из них скрывает. Сохрани пробелы и переносы строк в `title` и `note`. Измени только согласованное и передай весь массив.

- В `tables` есть только непустые списки. Для известной дисциплины отсутствие списка означает «строк нет», только если `status` есть в `present_statuses` и счётчик `unclassified_rows[status]` отсутствует или равен нулю. Иначе таблица не найдена или в ней есть заполненные строки без `vl`.
- До запроса CLI проверяет непустой `Key`, `Status` от 0 до 8, массив `Items`, все 16 полей, логические `ready`/`dl` и числовые `hours`/`normTime`. После GET он блокирует непроверенную таблицу и потерю прежних строк по `(title, dt, group)` с учётом повторов. Даже с `--allow-cardone-delete` клиент читает исходную страницу; если таблицу проверить нельзя, `baseline_available: false` и разницы по строкам нет.
- `CardOneSaveRemark` меняет только примечание к `Key`: `Status` и `Items` не нужны.
