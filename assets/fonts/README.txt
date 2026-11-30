assets/fonts/ — каталог для TTF-шрифтов с поддержкой кириллицы
=============================================================

СТАТУС: каталог пуст. DejaVuSans.ttf на машине разработки отсутствует и намеренно
НЕ был сгенерирован: поддельный или текстовый файл с расширением .ttf привёл бы к
непредсказуемому поведению fpdf2 (PDF с «кракозябрами» вместо кириллицы) и замаскировал
бы реальную проблему конфигурации. Конституция v1.0.1 (Additional Constraints) и
уточнение R-3 требуют, чтобы отсутствие шрифта было видимым, а не молчаливым.

ЧТО ЭТО ЗНАЧИТ ДЛЯ РАБОТЫ
-------------------------
PDF-экспорт РАБОТАЕТ без этого каталога. tools/exporters/pdf_exporter.py (задача T077)
ищет шрифт по цепочке и использует первый найденный:

  1. assets/fonts/DejaVuSans.ttf              <- этот каталог (приоритет)
  2. C:\Windows\Fonts\arial.ttf               <- проверено: присутствует
  3. C:\Windows\Fonts\calibri.ttf             <- проверено: присутствует
  4. C:\Windows\Fonts\segoeui.ttf             <- проверено: присутствует
  5. /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf     (Linux)
  6. /System/Library/Fonts/Supplemental/Arial.ttf        (macOS)

Если не найден ни один шрифт, экспорт возвращает FONT_MISSING с понятным сообщением —
«пустой» PDF вместо ошибки не создаётся (правило X-3 в contracts/tool-contracts.md).

КАК ПОЛОЖИТЬ DEJAVU (рекомендуется для воспроизводимости)
---------------------------------------------------------
DejaVu распространяется по свободной лицензии и допускается к коммиту в репозиторий.
Вариант А — скачать вручную:

  DejaVuSans.ttf      https://github.com/dejavu-fonts/dejavu-fonts/releases
  DejaVuSans-Bold.ttf (тот же релиз)

Вариант Б — скопировать из системного Python-окружения, где DejaVu уже есть:

  python -c "import matplotlib, pathlib; p=pathlib.Path(matplotlib.__file__).parent/'mpl-data'/'fonts'/'ttf'; print(p)"
  # скопировать DejaVuSans.ttf и DejaVuSans-Bold.ttf из найденного каталога сюда

Вариант В — на Linux взять из системного пакета:

  cp /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf assets/fonts/

Лицензия: см. https://dejavu-fonts.github.io/License.html (Bitstream Vera / Public Domain
для глифов DejaVu). При добавлении шрифтов положите рядом файл DejaVu-LICENSE.txt.

ПОЧЕМУ ЭТО НЕ БЛОКИРУЕТ ЗАДАЧИ T001-T023
-----------------------------------------
Задачи Phase 1 и Phase 2 не касаются PDF-экспорта: он реализуется в Phase 7 (T075-T081),
где сначала выполняется T077 (цепочка поиска шрифта) и T081 (тест цепочки с подменой
os.path.exists). Наличие или отсутствие файла в этом каталоге проверяется именно там.
На текущей машине цепочка разрешается шагом 2 (arial.ttf), поэтому кириллица в PDF
будет отрисована корректно.
